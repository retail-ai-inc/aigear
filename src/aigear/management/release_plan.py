"""Immutable delivery contracts. V1 manifests stay byte-compatible."""

from hashlib import sha256
import json
import re
from typing import Literal
from pydantic import ConfigDict, model_validator, field_validator
from .manifest import (
    Contract,
    Counter,
    Generation,
    Identifier,
    ObjectKey,
    ReleasePath,
    ReleaseFile,
    ReleaseInfo,
    Text,
    UTCTime,
)
from .asset_paths import validate_file_set, category_segment, artifact_path


def policy_version(value):
    if value == "legacy":
        return value
    version, kind, primary, extras = json.loads(value)
    if (
        type(version) != int
        or version != 2
        or kind not in ("workspace", "snapshot", "local", "mapping", "gcs")
    ):
        raise ValueError("Unsupported release policy")
    category_segment(primary)
    if not isinstance(extras, list) or any(artifact_path(item) != item for item in extras):
        raise ValueError("Invalid policy extras")
    return value


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


class Frozen(Contract):
    model_config = ConfigDict(frozen=True)


class Origin(Frozen):
    kind: Literal["workspace", "snapshot", "local", "gcs", "legacy"]
    key: ObjectKey
    bucket: Text | None = None
    generation: Generation | None = None
    sha256: Text | None = None
    snapshot_id: Identifier | None = None
    manifest_generation: Generation | None = None
    producer: Text | None = None

    @model_validator(mode="after")
    def check(self):
        if self.kind == "local":
            if not re.fullmatch("[0-9a-f]{64}", self.sha256 or "") or self.bucket or self.generation:
                raise ValueError("Invalid local identity")
        elif not self.generation or (self.kind != "legacy" and not self.bucket):
            raise ValueError("Missing fixed object")
        if self.kind in ("workspace", "snapshot", "legacy"):
            if not self.producer:
                raise ValueError("Missing producer")
            f = ReleaseFile.model_validate_json(self.producer)
            if (f.source_object.key, f.source_object.generation) != (self.key, self.generation):
                raise ValueError("Inconsistent producer")
        elif self.producer or self.snapshot_id or self.manifest_generation:
            raise ValueError("Unexpected managed identity")
        if self.kind == "snapshot" and not (self.snapshot_id and self.manifest_generation):
            raise ValueError("Missing snapshot identity")
        return self


class Candidate(Frozen):
    path: ReleasePath
    size: Counter
    crc32c: Text
    source: Origin

    @model_validator(mode="after")
    def check_producer(self):
        if self.source.producer:
            f = ReleaseFile.model_validate_json(self.source.producer)
            if (f.path, f.size, f.crc32c) != (self.path, self.size, self.crc32c):
                raise ValueError("Producer content differs")
        return self


class Delivered(Candidate):
    generation: Generation

    @property
    def producer(self):
        return ReleaseFile.model_validate_json(self.source.producer) if self.source.producer else None

    @property
    def source_path(self):
        return self.producer.source_path if self.producer else self.source.key

    @property
    def source_object(self):
        return self.producer.source_object if self.producer else None

    @property
    def producer_run_id(self):
        return self.producer.producer_run_id if self.producer else None

    @property
    def producer_step_revision(self):
        return self.producer.producer_step_revision if self.producer else None

    @property
    def step_name(self):
        return self.producer.step_name if self.producer else None

    @property
    def inputs(self):
        return self.producer.inputs if self.producer else []


class Delivery(Frozen):
    schema_version: Literal[2] = 2
    manifest_type: Literal["release"] = "release"
    pipeline_version: Identifier
    operation_id: Identifier
    policy: Text
    published_at: UTCTime
    files: tuple[Delivered, ...]
    committed: Literal[True] = True
    pending_operation: None = None
    validate_policy = field_validator("policy")(policy_version)

    @property
    def source_pipeline_version(self):
        return self.pipeline_version

    def committed_files(self):
        return list(self.files)

    @model_validator(mode="after")
    def complete(self):
        if not self.files:
            raise ValueError("Empty release")
        kind = "legacy" if self.policy == "legacy" else json.loads(self.policy)[1]
        allowed = {"local", "gcs"} if kind == "mapping" else {kind}
        if any(f.source.kind not in allowed for f in self.files):
            raise ValueError("Unexpected source kind")
        validate_file_set(f.path for f in self.files)
        return self


class ReleasePlan(Frozen):
    pipeline_version: Identifier
    target: ReleasePath
    release_uri: Text | None = None
    source_type: Literal["local", "gcs", "mapping", "workspace", "snapshot", "rollback"]
    policy: Text = "v2"
    plan_id: Text | None = None
    current_generation: Generation | None = None
    backup_generation: Generation | None = None
    files: tuple[Candidate, ...] = ()
    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    removed_files: tuple[Candidate, ...] = ()
    missing_current: tuple[ReleasePath, ...] = ()
    unchanged: tuple[str, ...] = ()
    total_bytes: Counter = 0
    staging_bytes: Counter = 0
    backup_bytes: Counter = 0
    backup_action: Literal["none", "create", "replace", "restore"] = "none"
    status: Literal["planned", "skipped"] = "planned"
    reason: str | None = None

    @model_validator(mode="after")
    def check(self):
        if self.status != "skipped":
            policy_version(self.policy)
            if not self.files:
                raise ValueError("Empty delivery")
            validate_file_set(f.path for f in self.files)
        return self

    def fingerprint(self):
        excluded = {"plan_id"}
        if not self.missing_current:
            excluded.add("missing_current")  # Preserve plans issued before repair support.
        return digest(self.model_dump(mode="json", exclude=excluded))


class DeliveryInfo(ReleaseInfo):
    files: list[Delivered]
    status_value: Literal["completed", "unchanged"] = "completed"

    @property
    def status(self):
        return self.status_value
