"""Generation-checked group reads and delivery target paths."""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Mapping

from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed, VersionMismatch
from aigear.db.storage_common import crc32c, file_digest
from .asset_errors import IntegrityError, InvalidArtifact, OperationIncomplete
from .asset_operations import verify_object
from .asset_paths import artifact_path, manifest_key, release_path, release_prefix, resolve_under
from .release_plan import Delivery
from .manifest import SnapshotManifest


@dataclass(frozen=True)
class ReleaseBundle:
    manifest: Delivery | SnapshotManifest
    manifest_generation: str
    files: Mapping[str, bytes | Path]


@contextmanager
def local_release_files(manager):
    from .lineage import select
    meta, snapshot, _ = select(manager, manager.pipeline_version, None)
    prefix = meta.name.rsplit("/", 1)[0]
    files = {}
    with TemporaryDirectory(prefix="aigear-release-") as root:
        for member in snapshot.committed_files():
            name = Path(member.path).name
            if name in files:
                raise InvalidArtifact("Ambiguous snapshot filename: " + name)
            target = resolve_under(Path(root), name)
            manager._bucket.download(f"{prefix}/{member.path}", target, generation=member.generation)
            if file_digest(target) != (member.size, member.crc32c):
                raise IntegrityError("Snapshot member checksum differs", phase="read")
            files[name] = target
        yield ReleaseBundle(snapshot, meta.generation, MappingProxyType(files))


@contextmanager
def read_release_files(bucket, path, *, max_attempts=3):
    """Yield verified release paths, removing all files when the caller exits."""
    with TemporaryDirectory(prefix="aigear-release-") as root:
        yield _read_group(bucket, path, max_attempts, Path(root))


def read_release(bucket, path, *, max_attempts=3):
    return _read_group(bucket, path, max_attempts, None)


def _read_group(bucket, path, max_attempts, root):
    """Read a whole fixed release group, confirming its manifest again at the end.

    No unversioned fallback or local cache is used. Decode every member before
    replacing a consumer's one current-group reference. An exception leaves the
    consumer's existing group untouched; a new consumer remains uninitialized.
    """
    prefix = release_path(path)
    if type(max_attempts) is not int or max_attempts <= 0:
        raise ValueError('max_attempts must be a positive integer')
    key = manifest_key(prefix)
    last = None
    for _ in range(max_attempts):
        try:
            meta = bucket.get_metadata(key)
            payload = bucket.read_bytes(key, generation=meta.generation)
            manifest = decode_release(payload)
            if not manifest.committed or manifest.pending_operation:
                raise OperationIncomplete('Release group is pending', phase='read')
            members = {}
            for file in manifest.files:
                if root is None:
                    data = bucket.read_bytes(f'{prefix}/{file.path}', generation=file.generation)
                    digest = len(data), crc32c(data)
                else:
                    data = resolve_under(root, file.path)
                    bucket.download(f'{prefix}/{file.path}', data, generation=file.generation)
                    digest = file_digest(data)
                if digest != (file.size, file.crc32c):
                    raise IntegrityError('Release member checksum differs', phase='read')
                members[file.path] = data
            if bucket.get_metadata(key).generation != meta.generation:
                raise VersionMismatch('Release manifest changed during read', phase='read')
            if bucket.read_bytes(key, generation=meta.generation) != payload:
                raise IntegrityError('Fixed manifest content changed', phase='read')
            return ReleaseBundle(manifest=manifest, manifest_generation=meta.generation,
                                 files=MappingProxyType(members))
        except IntegrityError as exc:
            if exc.phase != 'read':
                raise  # Unsupported/invalid schemas cannot be made readable by retrying.
            last = exc
        except (ObjectNotFound, PreconditionFailed, VersionMismatch, OperationIncomplete) as exc:
            last = exc
    raise OperationIncomplete('No complete consistent release group was available', phase='read', cause=last)


def decode_release(payload):
    try:
        data = json.loads(payload)
        if data.get("schema_version") == 2:
            if data.get("committed") is False:
                raise OperationIncomplete("Pending delivery", phase="read", operation_id=data.get("operation_id"))
            return Delivery.model_validate(data)
    except (ValueError, AttributeError, TypeError) as exc:
        raise IntegrityError("Invalid delivery manifest", cause=exc) from exc
    raise IntegrityError("Unsupported release schema")


def _read(bucket, key):
    try:
        meta = bucket.get_metadata(key)
    except ObjectNotFound:
        return None, None
    return meta, decode_release(bucket.read_bytes(key, generation=meta.generation))


def _validate(bucket, prefix, manifest):
    if manifest is None or not manifest.committed or manifest.pending_operation:
        raise InvalidArtifact('Release group is not committed', phase='validate')
    for file in manifest.files:
        verify_object(bucket, f'{prefix}/{file.path}', file)


def publication_extras(extra_files):
    if extra_files is not None and not isinstance(extra_files, (list, tuple)):
        raise ValueError('extra_files must be a list of explicit artifact file paths')
    if any(isinstance(item, dict) for item in extra_files or []):
        from .asset_paths import identifier
        normalized = []
        for item in extra_files:
            if isinstance(item, dict):
                if set(item) != {"path", "version", "asset_id"}:
                    raise ValueError("Expected path, version and asset_id")
                normalized.append(dict(path=artifact_path(item["path"]), version=identifier(item["version"]),
                                       asset_id=identifier(item["asset_id"])))
            else:
                normalized.append(artifact_path(item))
        return normalized
    extras = sorted(artifact_path(value) for value in (extra_files or []))
    if any(value.endswith('/') for value in (extra_files or [])) or len(set(extras)) != len(extras):
        raise InvalidArtifact('extra_files must contain distinct files', phase='preflight')
    return extras


class ReleaseManager:
    def __init__(self, assets):
        self.assets = assets

    @property
    def source_bucket(self):
        return self.assets._bucket

    @property
    def bucket(self):
        return self.assets._release_bucket

    def _setup(self, path):
        self.prefix = release_prefix(self.assets.pipeline_version, path)
        self.key = manifest_key(self.prefix)
        self.backup_prefix = 'backup/' + self.prefix
        self.backup_key = manifest_key(self.backup_prefix)
