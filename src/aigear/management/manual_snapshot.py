"""Import local files into a new snapshot without acquiring the running workspace."""
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from uuid import uuid4

from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed, VersionMismatch
from aigear.db.storage_common import file_digest
from .asset_errors import InvalidArtifact, IntegrityError
from .asset_operations import verify_object
from .asset_paths import artifact_path, manifest_key, snapshot_prefix, validate_file_set
from .lineage import reference_key
from .managed_io import _delete
from .manifest import Contract, Identifier, ProcessIdentity, UTCTime
from .manifest import ArtifactObject, SnapshotManifest, StepRecord
from .registration import Registration, identity


def _check_path(path):
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise InvalidArtifact(f"Linked paths are not supported: {path}")


def _sources(files, directory):
    if directory is not None:
        if files is not None or not directory:
            raise ValueError("Specify either files or a nonempty directory")
        root = Path(directory)
        _check_path(root)
        if not root.is_dir():
            raise InvalidArtifact("Expected a local model directory")
        files = {}

        def fail(error):
            raise error

        for parent, dirs, names in os.walk(root, onerror=fail):
            for child in dirs:
                _check_path(Path(parent) / child)
            for name in names:
                source = Path(parent) / name
                files[source.relative_to(root).as_posix()] = source
    if not isinstance(files, Mapping) or not files:
        raise ValueError("Expected a nonempty mapping of snapshot paths to local files")
    sources = {}
    for key, value in files.items():
        if artifact_path(key) != key:
            raise InvalidArtifact("Expected a category-relative file path")
        path = Path(value)
        _check_path(path)
        if not path.is_file():
            raise InvalidArtifact(f"Expected a regular file: {path}")
        sources[key] = path
    validate_file_set(sources)
    return sorted(sources.items())


class ManualImport(Contract):
    run: Identifier
    started: UTCTime
    executor: ProcessIdentity
    write_id: Identifier
    ready: SnapshotManifest | None = None


def _journal(version):
    return f"runtime/manual-imports/{version}/"


def _lookup(bucket, key):
    try:
        return bucket.get_metadata(key)
    except ObjectNotFound:
        return None


def _reconcile(manager, intent, journal):
    """Roll back partial uploads or finish a fully verified commit. Remove the intent last."""
    bucket = manager._bucket
    version, run = manager.pipeline_version, intent.run
    prefix = snapshot_prefix("assets", version, run, intent.started)
    key = manifest_key(prefix)
    existing = _lookup(bucket, key)
    snapshot = intent.ready
    if existing:
        status = "committed"
    elif _lookup(bucket, manifest_key(snapshot_prefix("trash", version, run, intent.started))):
        status = "retired"
    elif snapshot is not None:
        if (snapshot.run_id != run or snapshot.pipeline_version != version
                or snapshot.run_started_at != intent.started or not snapshot.sealed
                or snapshot.location != "assets" or not snapshot.committed):
            raise IntegrityError("Invalid manual commit intent")
        Registration(manager, run).load(snapshot)
        ref = bucket.get_metadata(reference_key(version, run))
        if ref.metadata.get("aigear_write_id") != intent.write_id:
            raise IntegrityError("Manual reference changed during recovery")
        for output in snapshot.committed_files():
            member = verify_object(bucket, f"{prefix}/{output.path}", output)
            if member.metadata.get("aigear_write_id") != intent.write_id:
                raise IntegrityError("Manual artifact ownership changed")
            if getattr(bucket, "managed", False):
                bucket._verify_file(member.name, output)
        try:
            bucket.write_json(key, snapshot.model_dump(mode="json"), if_generation_match="0")
        except PreconditionFailed:
            if not _lookup(bucket, key):
                raise
        status = "committed"
    else:
        members = bucket.list_metadata(prefix + "/")
        for sidecar in (Registration(manager, run).key, reference_key(version, run)):
            meta = _lookup(bucket, sidecar)
            if meta:
                members.append(meta)
        if any(m.metadata.get("aigear_write_id") != intent.write_id for m in members):
            raise IntegrityError("Manual import ownership changed during cleanup")
        for meta in members:
            _delete(bucket, meta.name, meta.generation)
        status = "cleaned"
    _delete(bucket, journal.name, journal.generation)
    return status


def recover_manual(manager, *, confirm_stopped=None):
    from .pipeline_runtime import process_stopped
    bucket = manager._bucket
    prefix = _journal(manager.pipeline_version)
    result = {}
    for meta in bucket.list_metadata(prefix):
        try:
            intent = ManualImport.model_validate_json(bucket.read_bytes(meta.name, generation=meta.generation))
        except (ObjectNotFound, VersionMismatch):
            continue
        if meta.name != prefix + intent.run + ".json":
            raise IntegrityError("Invalid manual import journal path")
        stopped = process_stopped(intent.executor)
        if stopped is None and confirm_stopped is not None:
            stopped = confirm_stopped(intent.run, intent.executor)
        if stopped is not True:
            result[intent.run] = "active_or_unknown"
            continue
        result[intent.run] = _reconcile(manager, intent, meta)
    return result


def register_manual(manager, files, directory, data):
    from .pipeline_runtime import process_identity
    sources = _sources(files, directory)
    recover_manual(manager)
    started = datetime.now(timezone.utc)
    run = uuid4().hex
    version = manager.pipeline_version
    prefix = snapshot_prefix("assets", version, run, started)
    key = manifest_key(prefix)
    bucket = manager._bucket
    intent = ManualImport(run=run, started=started, executor=process_identity(), write_id=uuid4().hex)
    journal = bucket.write_json(_journal(version) + run + ".json", intent.model_dump(mode="json"),
                                if_generation_match="0")
    marker = {"aigear_write_id": intent.write_id}

    def sidecar(name, payload):
        bucket.write_bytes(name, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
                           metadata=marker, content_type="application/json", if_generation_match="0")

    ready = None
    outputs = []
    try:
        for name, path in sources:
            size, checksum = file_digest(path)
            target = f"{prefix}/{name}"
            meta = bucket.upload(path, target, if_generation_match="0", metadata=marker)
            if (meta.size, meta.crc32c) != (size, checksum):
                raise IntegrityError("Manual file changed during upload")
            outputs.append(ArtifactObject(path=name, generation=meta.generation, size=size, crc32c=checksum))
        for output in outputs:
            verify_object(bucket, f"{prefix}/{output.path}", output)
        now = datetime.now(timezone.utc)
        step = StepRecord(status="succeeded", producer_run_id=run, producer_step_revision=uuid4().hex,
                          completed_at=now, outputs=outputs)
        snapshot = SnapshotManifest(pipeline_version=version, run_id=run, run_started_at=started,
            registered_at=now, updated_at=now, sealed_at=now, revision=1, source_revision=0,
            sealed=True, location="assets", included_steps=["manual"], steps={"manual": step},
            metadata_required=data is not None)
        if data is not None:
            record = Registration(manager, run)
            sidecar(record.key, dict(schema_version=1, operation_id=run, data=data, identity=identity(snapshot)))
        sidecar(reference_key(version, run), {"status": "assets", "holders": []})
        ready = intent.model_copy(update={"ready": snapshot})
        journal = bucket.write_json(journal.name, ready.model_dump(mode="json"),
                                    if_generation_match=journal.generation)
    except Exception:
        # A failed response can hide a successful transition to ready.
        current = bucket.get_metadata(journal.name)
        if current.generation == journal.generation:
            _reconcile(manager, intent, journal)
            raise
        if ManualImport.model_validate_json(bucket.read_bytes(current.name, generation=current.generation)) != ready:
            raise
        journal = current
    try:
        bucket.write_json(key, snapshot.model_dump(mode="json"), if_generation_match="0")
    except Exception:
        committed = _lookup(bucket, key)
        if not committed or SnapshotManifest.from_json(
                bucket.read_bytes(key, generation=committed.generation)) != snapshot:
            raise
    _delete(bucket, journal.name, journal.generation)
    return manager._info(snapshot).model_copy(update=data or {})
