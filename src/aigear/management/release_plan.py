"""Immutable delivery contracts. V1 manifests stay byte-compatible."""

from hashlib import sha256
import json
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
    version, kind, primary, extras = json.loads(value)
    if (
        type(version) != int
        or version != 2
        or kind != "snapshot"
    ):
        raise ValueError("Unsupported release policy")
    if primary is not None:
        category_segment(primary)
    elif not isinstance(extras, list) or not extras or not all(isinstance(item, str) for item in extras):
        raise ValueError("Explicit release requires snapshot file paths")
    if not isinstance(extras, list) or any(artifact_path(item["path"] if isinstance(item, dict) else item) != (item["path"] if isinstance(item, dict) else item) for item in extras):
        raise ValueError("Invalid policy extras")
    return value


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


class Frozen(Contract):
    model_config = ConfigDict(frozen=True)


class Origin(Frozen):
    version: Identifier
    kind: Literal["snapshot"]
    key: ObjectKey
    bucket: Text
    generation: Generation
    snapshot_id: Identifier
    manifest_generation: Generation
    producer: Text

    @model_validator(mode="after")
    def check(self):
        f = ReleaseFile.model_validate_json(self.producer)
        if (f.source_object.key, f.source_object.generation) != (self.key, self.generation):
            raise ValueError("Inconsistent producer")
        if not self.key.startswith(f"assets/{self.version}/{self.snapshot_id}_"):
            raise ValueError("Invalid snapshot location")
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


class Root(Frozen):
    version: Identifier
    asset_id: Identifier
    generation: Generation


class Delivery(Frozen):
    root: Root | None = None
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
        if not self.files or not self.root or self.root.version != self.pipeline_version:
            raise ValueError("Empty release or invalid root")
        kind = "legacy" if self.policy == "legacy" else json.loads(self.policy)[1]
        allowed = {"local", "gcs"} if kind == "mapping" else {kind}
        if any(f.source.kind not in allowed for f in self.files):
            raise ValueError("Unexpected source kind")
        validate_file_set(f.path for f in self.files)
        return self


class ReleasePlan(Frozen):
    root: Root | None = None
    pipeline_version: Identifier
    target: ReleasePath
    release_uri: Text | None = None
    source_type: Literal["snapshot", "rollback"]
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
            if not self.root or self.root.version != self.pipeline_version:
                raise ValueError("Invalid release root")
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
