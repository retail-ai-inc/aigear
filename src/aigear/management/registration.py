"""Run-scoped sidecars survive snapshot relocation and bind to immutable members."""

import json
import math
import re
from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed
from .asset_errors import OperationIncomplete, SnapshotConflict
from .release_plan import digest


def validate(description, metrics, tags):
    if not isinstance(description, str) or not isinstance(metrics, dict) or not isinstance(tags, dict):
        raise ValueError("Expected text, metrics and tags")
    if not all(isinstance(k, str) and k.strip() for k in (*metrics, *tags)):
        raise ValueError("Invalid metadata key")
    if not all(type(v) is int or (type(v) is float and math.isfinite(v)) for v in metrics.values()):
        raise ValueError("Expected finite metrics")
    if not all(isinstance(v, str) for v in tags.values()):
        raise ValueError("Expected text tags")
    value = dict(description=description, metrics=metrics, tags=tags)
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(raw.encode()) > 16384 or re.search(
        r"(?i)password|passwd|secret|token|credential|authorization|bearer |private[ _-]?key|api[ _-]?key|signature=|://[^/ ]+@|AKIA[A-Z0-9]{16}",
        raw,
    ):
        raise ValueError("Sensitive or oversized metadata")
    return value


def identity(snapshot):
    from .assets import _step_identity

    return digest(
        [
            snapshot.pipeline_version,
            snapshot.run_id,
            snapshot.run_started_at.isoformat(),
            {name: _step_identity(step) for name, step in snapshot.steps.items()},
        ]
    )


class Registration:
    def __init__(self, assets, run, location="assets"):
        self.bucket = assets._bucket
        root = "trash" if location == "trash" else "runtime"
        self.key = f"{root}/registrations/{assets.pipeline_version}/{run}.json"

    def read(self, index=None):
        if index is None:
            try:
                meta = self.bucket.get_metadata(self.key)
            except ObjectNotFound:
                return None, None
        else:
            meta = index.get(self.key)
            if not meta:
                return None, None
        if meta.size > 32768:
            raise SnapshotConflict("Registration record too large")
        if index is not None and hasattr(self.bucket, "_read_listed"):
            value = json.loads(self.bucket._read_listed(meta))
        else:
            value = self.bucket.read_json(self.key, generation=meta.generation)
        if value.get("schema_version") != 1:
            raise SnapshotConflict("Unknown registration version")
        validate(**value["data"])
        return meta, value

    def begin(self, data, operation_id):
        try:
            self.bucket.write_json(
                self.key,
                dict(schema_version=1, operation_id=operation_id, data=data, identity=None),
                if_generation_match="0",
            )
        except PreconditionFailed:
            _, value = self.read()
            if value["data"] != data or (
                not value["identity"] and value.get("operation_id", operation_id) != operation_id
            ):
                raise SnapshotConflict("Conflicting registration metadata")

    def finish(self, snapshot, generation):
        meta, value = self.read()
        if not value:
            raise SnapshotConflict("Missing registration intent")
        if value["identity"] is None:
            value.update(identity=identity(snapshot), manifest_generation=generation)
            try:
                self.bucket.write_json(self.key, value, if_generation_match=meta.generation)
            except PreconditionFailed:
                pass
        return self.load(snapshot)

    def load(self, snapshot, index=None):
        _, value = self.read(index)
        if not value:
            if snapshot.metadata_required:
                raise SnapshotConflict("Required registration metadata missing")
            return {}
        if value["identity"] is None:
            raise OperationIncomplete("Registration metadata pending")
        if value["identity"] != identity(snapshot):
            raise SnapshotConflict("Snapshot identity changed")
        return value["data"]


def move_registration(assets, snapshot, location, retired_at):
    """Move after member cleanup, before clearing the destination pending flag."""
    source = Registration(assets, snapshot.run_id, snapshot.location)
    target = Registration(assets, snapshot.run_id, location)
    meta, value = source.read()
    dest, existing = target.read()
    if not meta and not dest:
        return
    if meta:
        source.load(snapshot)
        if dest and existing != value:
            raise SnapshotConflict("Conflicting registration destination")
        if not dest:
            source.bucket.write_json(target.key, value, if_generation_match="0", custom_time=retired_at)
    target.load(snapshot)
    dest, existing = target.read()
    if dest.custom_time != retired_at or (meta and existing != value):
        raise SnapshotConflict("Registration retention mismatch")
    if meta:
        source.bucket.delete(source.key, if_generation_match=meta.generation)
