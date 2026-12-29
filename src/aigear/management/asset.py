import os
from pathlib import Path
from typing import Literal, Generic, TypeVar, overload
from contextlib import nullcontext, contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from tempfile import TemporaryDirectory
from threading import local
from aigear.management.assets import Assets
from aigear.management.asset_paths import ARTIFACT_CATEGORIES, category_segment
from aigear.management.asset_errors import InvalidAssetTypeError, InvalidAssetPath, AssetNotFoundError, MissingArtifact

from aigear.common.asset_context import RunOwnership, active_context
from aigear.common.config import AigearConfig
from aigear.db.bucket import LocalGCSMock, RealGCS
from aigear.db.storage_common import file_digest, storage_call
from aigear.management.asset_errors import ExecutionConflict, IntegrityError, InvalidArtifact
from aigear.management.asset_paths import artifact_path, identifier, local_asset_roots, resolve_under, workspace_prefix
from aigear.management.artifact_validity import valid_step
from aigear.management.manifest import ManagedInput, ObjectVersion
from aigear.management.managed_io import finish_write, prepare_write


class _FileIO:
    _work = None

    @property
    def _local(self):
        return isinstance(self._client_io, LocalGCSMock) and self._client_io.managed

    def _path(self, name):
        if not isinstance(name, str):
            raise TypeError("Expected a file name")
        if name.endswith("/"):
            raise InvalidAssetPath("Expected a file")
        return artifact_path(f"{self.data_type}/{name}")

    def _context(self, required=True):
        context = active_context(required=required)
        if context is not None:
            left, right = context.ownership.bucket, self._client_io
            if (context.ownership.pipeline_version != self.pipeline_version or type(left) is not type(right)
                    or str(left.bucket_name) != str(right.bucket_name)):
                raise ExecutionConflict("Asset client belongs to another workspace", phase="context")
        return context

    def _source(self, file_name):
        context = self._context(required=False)
        if context is None:
            manifest, _ = RunOwnership(self._client_io, self.pipeline_version).read()
        else:
            manifest, _ = context.current()
        if manifest.pending_operation:
            raise ExecutionConflict("Workspace operation prevents reading", phase="download")
        path = self._path(file_name)
        found = [(name, step) for name, step in manifest.steps.items() if any(o.path == path for o in step.outputs)]
        if not found:
            raise MissingArtifact("File has no committed producer", phase="download")
        if len(found) != 1:
            raise InvalidArtifact("Ambiguous producer", phase="download")
        name, step = found[0]
        if context and name == context.step:
            raise InvalidArtifact("A step cannot consume its own production", phase="download")
        valid_step(manifest, name, self._client_io, workspace_prefix(self.pipeline_version))
        output = next(o for o in step.outputs if o.path == path)
        source = ManagedInput(run_id=step.producer_run_id, step_name=name, step_revision=step.producer_step_revision,
                              artifact=path, size=output.size, crc32c=output.crc32c, observed_object=ObjectVersion(key=self.get_bucket_blob(file_name), generation=output.generation))
        return output, source, context

    @staticmethod
    def _record(context, source):
        if context:
            manifest, generation = context.current()
            for original in manifest.execution.retry_inputs:
                if (original.kind == source.kind and getattr(original, "artifact", None) == source.artifact
                        and original != source):
                    raise ExecutionConflict("Input differs from the interrupted attempt", phase="input")
            if source not in manifest.pending_step.inputs:
                if manifest.pending_step.prepared_at:
                    raise ExecutionConflict("Training inputs are frozen after registration")
                manifest.pending_step.inputs.append(source)
                context.ownership._write(manifest, generation, "input")

    def _read_guard(self):
        return RunOwnership(self._client_io, self.pipeline_version).external_read()

    def download(self, file_name: str) -> Path:
        if self._context(required=False) is not None:
            return self._download(file_name)
        with self._read_guard():
            return self._download(file_name)

    def _download(self, file_name: str) -> Path:
        output, source, context = self._source(file_name)
        key = source.observed_object.key
        if self._local:
            target = self._client_io._member(key)
            if not target.is_file():
                raise IntegrityError("Local artifact missing", phase="download")
            with storage_call("download"):
                if file_digest(target) != (output.size, output.crc32c):
                    raise IntegrityError("Local file changed", phase="download")
        else:
            target = self._working_path(self._path(file_name), context)
            self._client_io.download(key, target, generation=output.generation)
            # The backend validates the pinned generation, size and CRC before
            # replacement. _source checks it against the manifest again below.
        confirmed, confirmed_source, _ = self._source(file_name)
        if (confirmed, confirmed_source) != (output, source):
            raise InvalidArtifact("Artifact changed while reading", phase="download")
        self._record(context, source)
        return target

    def _address(self, name):
        key = self.get_bucket_blob(name)
        if self._local:
            return str(self._client_io._member(key))
        return f"gs://{self._client_io.bucket_name}/{key}"

    def _upload(self, file_name: str) -> str:
        context = self._context()
        path = self.get_local_path(file_name)
        member = self._path(file_name)
        manifest, _ = context.current()
        intent = next((w for w in manifest.pending_step.writes if w.path == member), None)
        if intent is None:
            intent = prepare_write(context, member)
        meta = self._client_io.upload(path, self.get_bucket_blob(file_name),
            if_generation_match=intent.expected_generation, metadata={"aigear_write_id": intent.write_id})
        finish_write(context, intent, meta)
        return self._address(file_name)

    def _copy(self, source_file_name: str, destination_file_name: str) -> str:
        context = self._context()
        output, source, _ = self._source(source_file_name)
        intent = prepare_write(context, self._path(destination_file_name))
        meta = self._client_io.copy_blob(source.observed_object.key, self.get_bucket_blob(destination_file_name),
            source_generation=output.generation, if_generation_match=intent.expected_generation,
            metadata={"aigear_write_id": intent.write_id})
        if (meta.size, meta.crc32c) != (output.size, output.crc32c):
            raise IntegrityError("Copy checksum differs", phase="copy")
        finish_write(context, intent, meta)
        self._record(context, source)
        return self._address(destination_file_name)

    def get_local_path(self, local_file_name: str) -> Path:
        path = self._path(local_file_name)
        context = self._context(required=False)
        if self._local:
            target = self._client_io._member(self.get_bucket_blob(local_file_name))
            if context:
                manifest, _ = context.current()
                pending = manifest.pending_step
                if not any(w.path == path for w in pending.writes):
                    previous = next((o for o in pending.outputs if o.path == path), None)
                    if previous:
                        self._client_io._verify_file(self.get_bucket_blob(local_file_name), previous)
                    elif target.exists():
                        if any(o.path == path for step in manifest.steps.values() for o in step.outputs):
                            raise InvalidAssetPath("Output already owned by another producer")
                        raise ExecutionConflict("Unmanaged local destination", phase="write")
                    intent = prepare_write(context, path)
                    self._client_io._reserve(self.get_bucket_blob(local_file_name), intent.write_id)
        else:
            if context:
                manifest, _ = context.current()
                if not any(w.path == path for w in manifest.pending_step.writes):
                    prepare_write(context, path)
            return self._working_path(path, context)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _working_path(self, path, context):
        session = getattr(self, "manager", self)
        worker = context.worker if context else None
        if session._work is None or getattr(session, "_worker", None) != worker:
            session._worker = worker
            session._work = TemporaryDirectory(prefix="aigear-")
            if context:
                context.resources.callback(session._work.cleanup)
        target = resolve_under(Path(session._work.name), path)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def get_bucket_blob(self, bucket_file_name: str) -> str:
        return f"{workspace_prefix(self.pipeline_version)}/{self._path(bucket_file_name)}"


class AssetManagement(_FileIO):
    @property
    def _client_io(self):
        return self.bucket_client

    @classmethod
    def from_config(cls, pipeline_version: str, data_type: Literal["dataset", "feature", "training"]):
        """Use the same training bucket and storage mode as the pipeline runtime."""
        gcp = AigearConfig.get_config().gcp
        return cls(pipeline_version, data_type, project_id=gcp.gcp_project_id,
                   bucket_name=gcp.bucket.train_bucket.bucket_name, bucket_on=gcp.bucket.on)

    def __init__(self, pipeline_version: str, data_type: Literal["dataset", "feature", "training"],
                 project_id=None, bucket_name=None, bucket_on=True):
        self.pipeline_version = identifier(pipeline_version)
        self.project_dir = Path.cwd()
        if not isinstance(data_type, str) or data_type.split("/")[0] not in ARTIFACT_CATEGORIES:
            raise InvalidAssetPath("Expected dataset, feature or training")
        self.data_type = data_type
        artifact_path(f"{data_type}/file")
        self.local_asset_path = self.project_dir / "asset"
        if bucket_on:
            self.bucket_client = RealGCS(project_id, bucket_name)
        else:
            if not bucket_name:
                raise ValueError("bucket_name is required when bucket_on=False (local mode).")
            self.bucket_client = LocalGCSMock(project_id, local_asset_roots(self.project_dir, bucket_name, pipeline_version))

    def upload(self, file_name: str) -> None:
        self._upload(file_name)

    def copy_blob(self, source_file_name: str, destination_file_name: str) -> None:
        self._copy(source_file_name, destination_file_name)


class AssetLocation(StrEnum):
    RUNNING = "running"
    ASSETS = "assets"


class AssetType(StrEnum):
    DATASET = "dataset"
    FEATURES = "features"
    TRAINING = "training"
    CHECKPOINT = "checkpoint"
    METRICS = "metrics"
    REPORT = "report"


@dataclass(frozen=True)
class AssetMetadata:
    path: str
    size: int
    crc32c: str
    generation: str | None
    updated_at: datetime


T = TypeVar("T", bound=StrEnum)
_UNSET = object()


def _argument(value, alias, default=_UNSET):
    if alias is not _UNSET:
        if value is not _UNSET:
            raise TypeError("Specify only one asset_type or data_type argument")
        return alias
    if value is default is _UNSET:
        raise TypeError("asset_type is required")
    return default if value is _UNSET else value


class AssetManager(Assets, Generic[T]):
    @contextmanager
    def read_release_files(self, *, path=None, max_attempts=3):
        """Keep a verified group alive only for the duration of the consumer load."""
        from .asset_paths import release_prefix
        from .release import read_release_files
        prefix = release_prefix(self.pipeline_version, path)
        if not self.bucket_on:
            from .release import local_release_files
            if prefix != self.pipeline_version:
                raise InvalidArtifact("Local snapshots have no custom release path")
            with local_release_files(self) as group:
                yield group
            return
        with read_release_files(self._release_bucket, prefix, max_attempts=max_attempts) as group:
            if group.manifest.pipeline_version != self.pipeline_version:
                raise IntegrityError("Unexpected release pipeline")
            expected = os.environ.get("AIGEAR_RELEASE_ID")
            if expected and group.manifest.operation_id != expected:
                raise IntegrityError("Loaded release differs from deployment", phase="read")
            yield group

    def release_files_path(self, *names: str | Path, path=None, max_attempts=3):
        """Return one Path, an ordered tuple, or the full mapping until close().

        Each release prefix is pinned on first read for this manager.
        """
        from .asset_paths import relative_path, release_prefix

        if type(max_attempts) is not int or max_attempts <= 0:
            raise ValueError("max_attempts must be a positive integer")
        keys = []
        for name in names:
            value = name.as_posix() if isinstance(name, Path) else name
            if relative_path(value) != value:
                raise InvalidAssetPath("Expected a file name")
            keys.append(value.rsplit("/", 1)[-1])
        prefix = release_prefix(self.pipeline_version, path)
        with self.selection.lock:
            if prefix not in self._release_files:
                group = self.selection.resources.enter_context(
                    self.read_release_files(path=path, max_attempts=max_attempts)
                )
                self._release_files[prefix] = group.files
            files = self._release_files[prefix]
        if not keys:
            return files
        try:
            paths = tuple(files[key] for key in keys)
        except KeyError as exc:
            raise MissingArtifact(f"File missing from release: {exc.args[0]}") from exc
        return paths[0] if len(paths) == 1 else paths

    def publish_model(self, *, asset_id=None, files=None, extra_files=None, path=None,
                        dry_run=False, expected_plan_id=None):
        """Publish all training outputs plus extras, or only the snapshot paths in files."""
        from .lineage import select
        from .release import publication_extras
        from .asset_paths import release_prefix
        if release_prefix(self.pipeline_version, path).split("/")[0] != self.pipeline_version:
            raise ValueError("Release target must belong to the manager version")
        primary = "training"
        if files is not None:
            if extra_files is not None:
                raise ValueError("Specify either files or extra_files")
            if not isinstance(files, (list, tuple)) or not files or not all(isinstance(f, str) for f in files):
                raise ValueError("files must be a nonempty list of snapshot paths")
            primary = None
            extras = publication_extras(files)
        else:
            extras = publication_extras(extra_files)
        if self.bucket_on:
            context = active_context(required=False)
            if context:
                current, _ = context.current()
                pending = current.pending_step
                if context.step == current.execution.training_step:
                    if not pending.prepared_at or asset_id not in (None, context.run_id):
                        raise InvalidArtifact("Register this training run before release")
                    asset_id = context.run_id
                elif pending.writes_started and not dry_run:
                    raise InvalidArtifact("Finish output tasks before release")
                if pending.delivery_operation and not dry_run:
                    return self._operation(pending.delivery_operation, resume=True,
                        selection=(release_prefix(self.pipeline_version, path), asset_id, primary, extras, expected_plan_id))
            _, root, _ = select(self, self.pipeline_version, asset_id, preview=dry_run)
            asset_id = root.run_id
        return self._deliver(path, "snapshot", None, asset_id, primary, extras, dry_run, expected_plan_id)

    def rollback_release(self, *, path=None, dry_run=False, expected_plan_id=None):
        return self._deliver(path, "rollback", None, None, None, [], dry_run, expected_plan_id)

    def _deliver(self, path, kind, source, snapshot_id, primary, extras, dry_run, expected):
        from .asset_paths import release_prefix
        from .delivery import Publisher
        from .release_plan import ReleasePlan
        prefix = release_prefix(self.pipeline_version, path)
        if prefix.split("/")[0] != self.pipeline_version:
            raise ValueError("Release target must belong to the manager version")
        if not self.bucket_on:
            skipped = self._skip("rollback" if kind == "rollback" else "publish", dry_run=dry_run)
            if dry_run:
                return ReleasePlan(pipeline_version=self.pipeline_version, target=prefix, source_type=kind,
                                   status="skipped", reason="local_mode")
            return skipped
        with Publisher(self, path) as publisher:
            return publisher.run(kind, source, snapshot_id, primary, extras, dry_run, expected)

    def release_status(self, operation_id):
        return self._operation(operation_id)

    def resume_release(self, operation_id, *, confirm_stopped=None):
        return self._operation(operation_id, resume=True, confirm_stopped=confirm_stopped)

    def _operation(self, operation_id, **options):
        from .asset_paths import identifier
        from .delivery import Publisher
        identifier(operation_id)
        if not self.bucket_on:
            return self._skip("resume" if options else "status")
        with Publisher(self) as publisher:
            return publisher.operation(operation_id, **options)

    def __init__(self, pipeline_version, *, asset_type_enum=AssetType, **kwargs):
        if not isinstance(asset_type_enum, type) or not issubclass(asset_type_enum, StrEnum):
            raise TypeError("Expected a StrEnum class")
        members = asset_type_enum.__members__
        self._values = frozenset(category_segment(m.value) for m in members.values())
        if not members or len(members) != len(self._values):
            raise InvalidAssetTypeError("Expected a nonempty enum without aliases")
        from .lineage import Selection
        self.selection = Selection()
        self._release_files = {}
        self._reader = local()
        self._enum = asset_type_enum
        self._work = None
        super().__init__(pipeline_version, **kwargs)

    @classmethod
    @overload
    def from_config(cls, pipeline_version: str) -> "AssetManager[AssetType]": ...

    @classmethod
    @overload
    def from_config(cls, pipeline_version: str, *, asset_type_enum: type[T]) -> "AssetManager[T]": ...

    @classmethod
    @overload
    def from_config(cls, pipeline_version: str, *, data_type_enum: type[T]) -> "AssetManager[T]": ...

    @classmethod
    def from_config(cls, pipeline_version, *, asset_type_enum=_UNSET, data_type_enum=_UNSET):
        enum = _argument(asset_type_enum, data_type_enum, AssetType)
        gcp = AigearConfig.get_config().gcp
        settings = gcp.bucket
        manager = cls(pipeline_version, asset_type_enum=enum, project_id=gcp.gcp_project_id,
                      bucket_name=settings.train_bucket.bucket_name, bucket_on=settings.on,
                      release_bucket_name=getattr(getattr(settings, "release_bucket", None), "bucket_name", None))
        manager._settings = settings
        return manager

    def _resolve(self, value):
        if type(value) is self._enum:
            value = value.value
        elif type(value) is not str:
            raise TypeError(f"Expected {self._enum.__name__} or str, got {value!r}. Allowed {sorted(self._values)}")
        if value not in self._values:
            raise InvalidAssetTypeError(f"Unknown type {value!r}. Allowed {sorted(self._values)}")
        return value

    def switch(self, asset_type: T | str = _UNSET, *, data_type=_UNSET) -> "AssetScope[T]":
        return AssetScope(self, _argument(asset_type, data_type))

    @contextmanager
    def read_session(self):
        """Protect the whole load, including deserialization, from managed writers."""
        if active_context(required=False) is not None:
            raise ExecutionConflict("Group reads require an external reader", phase="read")
        if getattr(self._reader, "active", False):
            yield self
            return
        with self._ownership().external_read():
            self._reader.active = True
            try:
                yield self
            finally:
                self._reader.active = False

    def release_stopped_reader(self, asset_id, holder, *, version=None, confirm_stopped):
        from .lineage import reference
        if not holder.startswith("reader/") or not confirm_stopped(holder):
            raise ExecutionConflict("Reader stop not confirmed")
        return reference(self._bucket, version or self.pipeline_version, asset_id, remove=holder)

    def lineage(self, *, version=None, asset_id=None):
        from .lineage import select, trace
        meta, snapshot, _ = select(self, version, asset_id)
        return trace(self._bucket, meta, snapshot)

    def download_snapshot(self, *, version=None, asset_id=None):
        from .lineage import select
        meta, snapshot, info = select(self, version, asset_id)
        return info.model_copy(update={"generation": meta.generation})

    def close(self):
        self._release_files.clear()
        self.selection.close()
        if self._work:
            self._work.cleanup()
            self._work = None
        for client in (self._client, self._release_client):
            if client:
                client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


@dataclass(frozen=True)
class AssetScope(_FileIO, Generic[T]):
    manager: AssetManager[T]
    data_type: str

    def download(self, file_name, *, source=AssetLocation.RUNNING, version=None, asset_id=None):
        if AssetLocation(source) == AssetLocation.RUNNING:
            if version is not None or asset_id is not None:
                raise ValueError("Running reads cannot select a snapshot")
            return super().download(file_name)
        from .lineage import download
        return download(self, self._path(file_name), version, asset_id)

    def __post_init__(self):
        object.__setattr__(self, "data_type", self.manager._resolve(self.data_type))

    @property
    def pipeline_version(self):
        return self.manager.pipeline_version

    @property
    def _client_io(self):
        return self.manager._bucket

    def upload(self, file_name: str) -> str:
        return self._upload(file_name)

    def copy_blob(self, source_file_name: str, destination_file_name: str) -> str:
        return self._copy(source_file_name, destination_file_name)

    def _read_guard(self):
        return self.manager.read_session()

    def _query(self, name=None):
        prefix = self.data_type + "/"
        wanted = self._path(name) if name is not None else None
        if not self.manager.bucket_on and active_context(required=False) is None:
            roots = local_asset_roots(self.manager.project_dir, self.manager.bucket_name, self.pipeline_version)
            from aigear.db.local_bucket import LocalBucketReader
            reader = LocalBucketReader(self.manager.project_id, roots)
            if not reader._database.exists():
                return {}
        context = self._context(required=False)
        owner = RunOwnership(self._client_io, self.pipeline_version)
        with nullcontext() if context else self._read_guard():
            manifest, _ = context.current() if context else owner.read()
            found = {}
            for producer, step in manifest.steps.items():
                if step.status != "succeeded" or (context and producer == context.step):
                    continue
                checked = False
                for obj in step.outputs:
                    if not obj.path.startswith(prefix) or (wanted and wanted != obj.path):
                        continue
                    relative = obj.path[len(prefix):]
                    if relative in found:
                        raise InvalidArtifact("Ambiguous producer", phase="query")
                    try:
                        if not checked:
                            valid_step(manifest, producer, self._client_io, workspace_prefix(self.pipeline_version))
                            checked = True
                    except InvalidArtifact as exc:
                        raise IntegrityError("Committed artifact is invalid", phase="query", cause=exc) from exc
                    if not self.manager.bucket_on:
                        self._client_io._check_query(self.get_bucket_blob(relative), obj)
                    found[relative] = AssetMetadata(relative, obj.size, obj.crc32c,
                                                   obj.generation if self.manager.bucket_on else None, step.completed_at)
            return found

    def exists(self, name: str) -> bool:
        self._path(name)
        return name in self._query(name)

    def list_files(self) -> list[str]:
        return sorted(self._query())

    def get_metadata(self, name: str) -> AssetMetadata:
        self._path(name)
        result = self._query(name)
        if name not in result:
            raise AssetNotFoundError("No committed file", phase="query")
        return result[name]
