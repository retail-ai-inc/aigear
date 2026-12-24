"""Bucket-scoped, version-fenced delivery with a durable journal per operation."""

from datetime import datetime, timezone
import json
from hashlib import sha256
from uuid import uuid4
from typing import Literal
from pydantic import Field
from aigear.common.asset_context import active_context
from aigear.common.schema.bucket_schema import ObjectNotFound, VersionMismatch, PreconditionFailed
from .asset_errors import (
    BackupUnavailable,
    ExecutionConflict,
    IntegrityError,
    OperationIncomplete,
    SnapshotConflict,
    InvalidArtifact,
    BackupIntegrityError,
    ReleaseSizeError,
)
from aigear.db import bucket as storage
from .asset_paths import identifier, manifest_key, validate_file_set
from .asset_operations import verify_object
from .manifest import Contract, ReleaseManifest, Identifier, Generation
from .release import ReleaseManager, _read, _validate
from .release_plan import Candidate, Delivered, Delivery, DeliveryInfo, Origin, ReleasePlan
from .release_sources import Sources, overlap

ROOT = "_aigear/releases"
INDEX = ROOT + "/targets.json"


def metadata(bucket, key):
    try:
        return bucket.get_metadata(key)
    except ObjectNotFound:
        return None


def candidates(group):
    if not group:
        return []
    return [Candidate(path=f.path, size=f.size, crc32c=f.crc32c, source=f.source) for f in group.files]


def equivalent(a, b):
    return a == b


class Journal(Contract):
    schema_version: Literal[2] = 2
    operation_id: Identifier
    owner: Identifier | None
    attempt: Identifier | None = None
    linked: bool = True
    plan: ReleasePlan
    current: Delivery | ReleaseManifest | None
    backup: Delivery | ReleaseManifest | None
    phase: Literal["preparing", "staged", "backup", "publishing", "cleaning", "completed", "aborted"] = (
        "preparing"
    )
    progress: dict[str, Generation] = Field(default_factory=dict)
    result: Delivery | None = None
    verified_backup: Generation | None = None
    failure: Literal["BACKUP_INTEGRITY_FAILED"] | None = None


class Publisher(ReleaseManager):
    def __init__(self, assets, path=None):
        super().__init__(assets)
        self._setup(path)
        self.sources = Sources(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        for client in self.sources.clients.values():
            client.close()

    def registry(self, op=None, *, finish=False, legacy=False, aborted=False):
        for attempt in range(5):
            try:
                return self._registry_cas(op, finish, legacy, aborted)
            except (PreconditionFailed, VersionMismatch):
                if attempt == 4:
                    raise ExecutionConflict("Release registry changed concurrently")

    def _registry_cas(self, op, finish, legacy, aborted):
        meta = metadata(self.bucket, INDEX)
        data = (
            self.bucket.read_json(INDEX, generation=meta.generation)
            if meta
            else {"version": 2, "targets": {}}
        )
        if data["version"] != 2:
            raise IntegrityError("Unknown registry")
        targets = data["targets"]
        for key, owner in targets.items():
            if not overlap(key, self.prefix):
                continue
            # An idle entry still identifies a prefix permanently managed by v2.
            if key != self.prefix or (owner and owner != op) or (legacy and owner is None):
                raise ExecutionConflict("Overlapping or occupied target", operation_id=owner)
        if op:
            if finish and targets.get(self.prefix) != op:
                if targets.get(self.prefix) is None:
                    return
                raise ExecutionConflict("Lost target")
            # Remember whether the reservation predates any permanent v2 claim.
            # A retry must preserve that distinction, including over a v1 target.
            provisional = data.setdefault("provisional", [])
            if not finish and self.prefix not in targets:
                provisional.append(self.prefix)
            if finish and (legacy or (aborted and self.prefix in provisional)):
                del targets[self.prefix]
            else:
                targets[self.prefix] = None if finish else op
            if finish and self.prefix in provisional:
                provisional.remove(self.prefix)
            self.bucket.write_json(INDEX, data, if_generation_match=meta.generation if meta else "0")

    def check_prefix(self, prefix, allowed):
        parent = ""
        for part in prefix.split("/"):
            child = parent + part
            if hasattr(self.bucket, "_list_level"):
                for item in self.bucket._list_level(parent):
                    if item.rstrip("/").casefold() == child.casefold() and item != child + "/":
                        raise SnapshotConflict("Overlapping release alias or object")
                    if parent and item.casefold() == (parent + "manifest.json").casefold():
                        raise SnapshotConflict("Overlapping ancestor manifest")
            elif metadata(self.bucket, child) or (parent and metadata(self.bucket, parent + "manifest.json")):
                raise SnapshotConflict("Overlapping release object")
            parent = child + "/"
        if any(m.name not in allowed for m in self.bucket.list_metadata(parent)):
            raise SnapshotConflict("Overlapping object")

    def groups(self, rollback=False):
        cm, current = _read(self.bucket, self.key)
        bm, backup = _read(self.bucket, self.backup_key)
        missing = set()
        for prefix, group in ((self.prefix, current), (self.backup_prefix, backup)):
            if group:
                if group.pipeline_version != self.assets.pipeline_version:
                    raise SnapshotConflict("Target pipeline differs")
                if rollback and prefix == self.prefix and group.committed and not group.pending_operation:
                    for file in group.files:
                        try:
                            verify_object(self.bucket, prefix + "/" + file.path, file)
                        except ObjectNotFound:
                            missing.add(file.path)
                else:
                    _validate(self.bucket, prefix, group)
            allowed = (
                {prefix + "/" + f.path for f in group.files} | {manifest_key(prefix)} if group else set()
            )
            self.check_prefix(prefix, allowed)
        return cm, current, bm, backup, tuple(sorted(missing))

    def plan(self, kind, source, snapshot_id, primary, extras):
        if kind not in ("snapshot", "rollback") or source is not None:
            raise InvalidArtifact("Only registered snapshots may be published")
        self.registry()
        cm, self.current, bm, self.backup, missing = self.groups(kind == "rollback")
        policy = json.dumps([2, kind, primary, extras], separators=(",", ":"))
        if kind == "rollback":
            if not self.backup:
                raise BackupUnavailable("No backup")
            files = candidates(self.backup)
            policy = getattr(self.backup, "policy", "legacy")
        else:
            files = list(self.sources.managed(snapshot_id, primary, extras))
        if not files:
            raise InvalidArtifact("Empty source")
        files.sort(key=lambda f: f.path)
        validate_file_set(f.path for f in files)
        previous = {f.path: f for f in candidates(self.current)}
        new = {f.path: f for f in files}
        same = {k for k in new.keys() & previous.keys() if equivalent(new[k], previous[k])} - set(missing)
        total = sum(f.size for f in files)
        root = getattr(self.backup if kind == "rollback" else self.sources, "root", None)
        unchanged = (
            getattr(self.current, "root", None) == root and
            isinstance(self.current, Delivery)
            and self.current.policy == policy
            and len(same) == len(new) == len(previous)
        )
        backup_action = "none"
        if not unchanged:
            if kind == "rollback":
                backup_action = "restore"
            elif self.current:
                backup_action = "replace" if self.backup else "create"
        plan = ReleasePlan(
            root=root,
            pipeline_version=self.assets.pipeline_version,
            target=self.prefix,
            source_type=kind,
            policy=policy,
            release_uri=f"gs://{self.bucket.bucket_name}/{self.prefix}",
            current_generation=cm.generation if cm else None,
            backup_generation=bm.generation if bm else None,
            missing_current=missing,
            files=files,
            added=sorted(new.keys() - previous.keys()),
            removed=sorted(previous.keys() - new.keys()),
            removed_files=[previous[k] for k in sorted(previous.keys() - new.keys())],
            backup_action=backup_action,
            changed=sorted((new.keys() & previous.keys()) - same),
            unchanged=sorted(same),
            total_bytes=total,
            staging_bytes=0 if unchanged else total,
            backup_bytes=0 if unchanged or kind == "rollback" else sum(f.size for f in previous.values()),
        )
        return plan.model_copy(update={"plan_id": plan.fingerprint()})

    def run(self, kind, source, snapshot_id, primary, extras, dry_run, expected):
        p = self.plan(kind, source, snapshot_id, primary, extras)
        if expected is not None and p.plan_id != expected:
            raise SnapshotConflict("Stale delivery plan")
        self.preflight_size(p)
        if dry_run:
            return p
        if (
            isinstance(self.current, Delivery)
            and self.current.root == p.root
            and self.current.policy == p.policy
            and not (p.added or p.changed or p.removed)
        ):
            return self.info(self.current, bool(self.backup), "unchanged")
        op = uuid4().hex
        context = active_context(required=False)
        self.record = Journal(
            attempt=context.attempt if context else None, linked=context is None,
            operation_id=op, owner=uuid4().hex, plan=p, current=self.current, backup=self.backup
        )
        self.generation = "0"
        # Immutable source and target expectations are written exactly once.
        self.plan_generation = self.bucket.write_bytes(
            self.root + "/plan.json",
            self.record.model_dump_json(include={"plan", "current", "backup"}).encode(),
            if_generation_match="0",
            content_type="application/json",
        ).generation
        self.save()
        if context and p.root:
            manifest, generation = context.current()
            if manifest.pending_step.delivery_operation:
                raise SnapshotConflict("Delivery already linked")
            manifest.pending_step.delivery_operation = op
            context.ownership._write(manifest, generation, "delivery-link")
            self.record.linked = True
            self.save()
        return self.execute()

    def preflight_size(self, plan):
        """Bound the actual UTF-8 payload before reserving any resource."""

        def check(document):
            if len(document.model_dump_json().encode()) > storage.MANIFEST_LIMIT:
                raise ReleaseSizeError("Control document exceeds storage limit", phase="preflight")

        def estimate(files, policy):
            return Delivery(
                root=plan.root,
                pipeline_version=plan.pipeline_version,
                operation_id="f" * 32,
                policy=policy,
                published_at=datetime.now(timezone.utc).replace(microsecond=999999),
                files=[Delivered(**f.model_dump(), generation="9" * 20) for f in files],
            )

        result = estimate(plan.files, plan.policy)
        check(result)
        if self.current and plan.source_type != "rollback":
            check(estimate(candidates(self.current), getattr(self.current, "policy", "legacy")))
        check(
            Journal(
                operation_id="f" * 32, owner="f" * 32, plan=plan, current=self.current, backup=self.backup
            )
        )
        if len(result.model_dump_json().encode()) + 512 > storage.MANIFEST_LIMIT:
            raise ReleaseSizeError("Completion record exceeds storage limit", phase="preflight")

    def info(self, group, backup, status="completed"):
        uri = f"gs://{self.bucket.bucket_name}/"
        return DeliveryInfo(
            release_uri=uri + self.prefix,
            backup_uri=uri + self.backup_prefix if backup else None,
            source_pipeline_version=group.pipeline_version,
            files=group.files,
            operation_status="completed",
            operation_id=group.operation_id,
            status_value=status,
        )

    @property
    def root(self):
        return ROOT + "/" + self.record.operation_id

    def save(self, phase=None):
        if phase:
            self.record.phase = phase
        key = self.root + "/operation.json"
        if getattr(self, "plan_generation", None):
            state = self.record.model_dump(mode="json", exclude={"plan", "current", "backup", "progress"})
            state.update(schema_version=3, plan_generation=self.plan_generation)
            payload = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
        else:
            # Finish existing monolithic journals using their original protocol.
            payload = self.record.model_dump_json().encode()
        try:
            self.generation = self.bucket.write_bytes(
                key, payload, if_generation_match=self.generation, content_type="application/json"
            ).generation
        except Exception as exc:
            # A timeout can mean the conditional write succeeded. Continue only
            # when the exact journal, including this executor token, is durable.
            current = metadata(self.bucket, key)
            if current and self.bucket.read_bytes(key, generation=current.generation) == payload:
                self.generation = current.generation
                return
            raise OperationIncomplete(
                "Journal write failed",
                operation_id=self.record.operation_id,
                phase=self.record.phase,
                cause=exc,
            ) from exc

    def load_progress(self):
        r = self.record
        keys = [prefix + "/" + f.path for f in r.plan.files for prefix in (self.root + "/files", self.prefix)]
        if r.current and r.plan.source_type != "rollback":
            keys.extend(self.backup_prefix + "/" + f.path for f in r.current.files)
        expected = {sha256(k.encode()).hexdigest(): k for k in keys}
        prefix = self.root + "/progress/"
        for item in self.bucket.list_metadata(prefix):
            token, _, generation = item.name.removeprefix(prefix).partition("/")
            key = expected.get(token)
            if not key or not generation.isdecimal() or key in r.progress:
                raise IntegrityError("Invalid or duplicate delivery receipt")
            r.progress[key] = generation

    def operation(self, op, *, resume=False, confirm_stopped=None, selection=None):
        key = ROOT + "/" + identifier(op) + "/operation.json"
        self.generation = self.bucket.get_metadata(key).generation
        state = self.bucket.read_json(key, generation=self.generation)
        if state.get("schema_version") != 3:
            raise IntegrityError("Unsupported delivery journal")
        if state.get("schema_version") == 3:
            self.plan_generation = state.pop("plan_generation", None)
            if not isinstance(self.plan_generation, str) or not self.plan_generation.strip():
                raise IntegrityError("Missing frozen plan generation")
            fixed = self.bucket.read_json(ROOT + "/" + op + "/plan.json", generation=self.plan_generation)
            if (
                set(fixed) != {"plan", "current", "backup"}
                or set(fixed).intersection(state)
                or "progress" in state
            ):
                raise IntegrityError("Invalid frozen plan")
            state.update(fixed, schema_version=2)
        r = self.record = Journal.model_validate(state)
        p = r.plan
        self._setup(p.target)
        if (
            r.operation_id != op
            or p.pipeline_version != self.assets.pipeline_version
            or p.fingerprint() != p.plan_id
            or p.release_uri != f"gs://{self.bucket.bucket_name}/{self.prefix}"
        ):
            raise IntegrityError("Operation identity differs")
        validate_file_set(f.path for f in p.files)
        if not resume:
            return dict(
                operation_id=op,
                phase=r.phase,
                status=r.phase,
                release_uri=p.release_uri,
                recoverable=not r.owner and not r.failure and r.phase not in ("completed", "aborted"),
                error_code=r.failure,
                owner=r.owner,
                backup_available=not r.failure
                and bool(
                    p.backup_generation
                    or p.current_generation
                    and r.phase in ("publishing", "cleaning", "completed")
                ),
            )
        if selection is not None:
            target, root_id, primary, extras, expected = selection
            if (p.target != target or p.source_type != "snapshot"
                    or (root_id is not None and root_id != p.root.asset_id)
                    or json.loads(p.policy)[2:] != [primary, extras] or (expected is not None and expected != p.plan_id)):
                raise SnapshotConflict("Attempt already linked to another delivery")
        if not r.linked:
            workspace, _ = self.assets._ownership().read()
            pending = workspace.pending_step
            if not ((pending and pending.delivery_operation == op and pending.step_attempt_token == r.attempt)
                    or (workspace.execution and op in workspace.execution.delivery_operations.values())):
                raise ExecutionConflict("Unlinked delivery plan")
            r.linked = True
        if r.phase == "completed":
            return self.info(r.result, bool(p.backup_generation or p.current_generation))
        if r.phase == "aborted":
            raise SnapshotConflict("Preparation aborted")
        if r.owner and not (confirm_stopped and confirm_stopped(r.owner)):
            raise ExecutionConflict("Executor stop proof required")
        if getattr(self, "plan_generation", None):
            self.load_progress()
        r.failure = None
        self.retrying = True
        r.owner = uuid4().hex
        self.save()
        return self.execute()

    def transfer(self, key, f, old, source=None, src=None, generation=None):
        r = self.record
        meta = metadata(self.bucket, key)
        if meta and meta.metadata.get("aigear_operation") == r.operation_id:
            if r.progress.get(key, meta.generation) != meta.generation:
                raise SnapshotConflict("Replaced object")
        else:
            if key in r.progress or (meta.generation if meta else "0") != old:
                raise SnapshotConflict("Generation changed")
            opts = dict(
                if_generation_match=old,
                metadata={
                    "aigear_operation": r.operation_id,
                    "aigear_source_generation": generation,
                },
            )
            meta = source.copy_blob(src, key, destination_bucket=self.bucket, source_generation=generation, **opts)
        if (meta.size, meta.crc32c, meta.metadata.get("aigear_source_generation")) != (
            f.size,
            f.crc32c,
            generation,
        ):
            raise IntegrityError("Copy checksum or source differs")
        if key not in r.progress:
            if getattr(self, "plan_generation", None):
                # Object names encode a receipt without copying the complete plan or
                # requiring one read per receipt during recovery.
                token = sha256(key.encode()).hexdigest()
                self.bucket.write_bytes(
                    f"{self.root}/progress/{token}/{meta.generation}", b"", if_generation_match="0"
                )
            r.progress[key] = meta.generation
            if not getattr(self, "plan_generation", None):
                self.save()
        return meta.generation

    def stage(self):
        r = self.record
        p = r.plan
        versions = {x.path: x.generation for x in r.backup.files} if r.backup else {}
        for f in p.files:
            key = self.root + "/files/" + f.path
            s = f.source
            if p.source_type == "rollback":
                self.transfer(key, f, "0", self.bucket, self.backup_prefix + "/" + f.path, versions[f.path])
            else:
                self.transfer(key, f, "0", self.sources.client(s.bucket), s.key, s.generation)
        self.verify_stage()
        if p.source_type == "snapshot":
            _, _, primary, extras = json.loads(p.policy)
            if (
                tuple(
                    sorted(
                        self.sources.managed(p.root.asset_id, primary, extras),
                        key=lambda f: f.path,
                    )
                )
                != p.files
            ):
                raise SnapshotConflict("Snapshot changed during staging")
        self.save("staged")

    def verify_stage(self):
        for f in self.record.plan.files:
            key = self.root + "/files/" + f.path
            verify_object(self.bucket, key, Delivered(**f.model_dump(), generation=self.record.progress[key]))

    def install(self, backup=False):
        r = self.record
        p = r.plan
        prefix = self.backup_prefix if backup else self.prefix
        expected = (p.backup_generation if backup else p.current_generation) or "0"
        old = r.backup if backup else r.current
        prior = {f.path: f.generation for f in old.files} if old else {}
        if not backup:
            for path in p.missing_current:
                prior.pop(path, None)
        key = manifest_key(prefix)
        meta = metadata(self.bucket, key)
        selection = candidates(r.current) if backup else list(p.files)
        policy = getattr(r.current, "policy", "legacy") if backup else p.policy
        if meta and meta.metadata.get("aigear_operation") == r.operation_id:
            payload = self.bucket.read_json(key, generation=meta.generation)
            if payload.get("committed") is True:
                try:
                    group = Delivery.model_validate(payload)
                except ValueError as exc:
                    raise SnapshotConflict("Invalid committed group", cause=exc) from exc
                if (
                    group.operation_id != r.operation_id
                    or group.pipeline_version != p.pipeline_version
                    or group.root != (r.current.root if backup else p.root)
                    or group.policy != policy
                    or candidates(group) != selection
                    or any(r.progress.get(prefix + "/" + f.path) != f.generation for f in group.files)
                ):
                    raise SnapshotConflict("Unexpected delivery group")
                _validate(self.bucket, prefix, group)
                if backup:
                    r.verified_backup = meta.generation
                return group
            if payload != dict(schema_version=2, committed=False, operation_id=r.operation_id):
                raise SnapshotConflict("Invalid target reservation")
            expected = meta.generation
        else:
            if (meta.generation if meta else "0") != expected:
                raise SnapshotConflict("Manifest changed")
            expected = self.bucket.write_bytes(
                key,
                json.dumps(dict(schema_version=2, committed=False, operation_id=r.operation_id)).encode(),
                if_generation_match=expected,
                metadata={"aigear_operation": r.operation_id},
            ).generation
        files = []
        versions = {x.path: x.generation for x in r.current.files} if backup else {}
        for f in selection:
            if backup:
                src = self.prefix + "/" + f.path
                generation = versions[f.path]
            else:
                src = self.root + "/files/" + f.path
                generation = r.progress[src]
            target = prefix + "/" + f.path
            gen = self.transfer(target, f, prior.pop(f.path, "0"), self.bucket, src, generation)
            files.append(Delivered(**f.model_dump(), generation=gen))
        for path, gen in prior.items():
            name = prefix + "/" + path
            if metadata(self.bucket, name):
                self.bucket.delete(name, if_generation_match=gen)
        group = Delivery(
            root=getattr(r.current, "root", None) if backup else p.root,
            pipeline_version=p.pipeline_version,
            operation_id=r.operation_id,
            policy=policy,
            published_at=datetime.now(timezone.utc),
            files=files,
        )
        _validate(self.bucket, prefix, group)
        allowed = {prefix + "/" + f.path for f in group.files} | {key}
        if any(m.name not in allowed for m in self.bucket.list_metadata(prefix + "/")):
            raise SnapshotConflict("Unmanaged object appeared during publication")
        committed = self.bucket.write_bytes(
            key,
            group.model_dump_json().encode(),
            if_generation_match=expected,
            metadata={"aigear_operation": r.operation_id},
            content_type="application/json",
        )
        if backup:
            r.verified_backup = committed.generation
        return group

    def verify_backup(self):
        r = self.record
        rotated = r.current is not None and r.plan.source_type != "rollback"
        if not rotated and not r.backup:
            return
        try:
            meta, group = _read(self.bucket, self.backup_key)
            expected = r.verified_backup if rotated else r.plan.backup_generation
            if not meta or (expected and meta.generation != expected):
                raise IntegrityError("Backup generation changed")
            if rotated:
                if (
                    not isinstance(group, Delivery)
                    or group.operation_id != r.operation_id
                    or group.pipeline_version != r.plan.pipeline_version
                    or group.policy != getattr(r.current, "policy", "legacy")
                    or candidates(group) != candidates(r.current)
                    or any(
                        r.progress.get(self.backup_prefix + "/" + f.path) != f.generation for f in group.files
                    )
                ):
                    raise IntegrityError("Backup identity changed")
            elif group != r.backup:
                raise IntegrityError("Frozen backup differs")
            _validate(self.bucket, self.backup_prefix, group)
        except (ObjectNotFound, VersionMismatch, IntegrityError, InvalidArtifact, OperationIncomplete) as exc:
            raise BackupIntegrityError("Backup verification failed", phase="publishing", cause=exc) from exc

    def cleanup(self):
        for f in self.record.plan.files:
            key = self.root + "/files/" + f.path
            meta = metadata(self.bucket, key)
            if meta:
                if meta.metadata.get("aigear_operation") != self.record.operation_id:
                    raise SnapshotConflict("Staged object ownership changed")
                self.bucket.delete(key, if_generation_match=self.record.progress.get(key, meta.generation))

    def prepare(self):
        r = self.record
        p = r.plan
        cm, current, bm, backup, missing = self.groups(p.source_type == "rollback")
        if missing != p.missing_current:
            raise SnapshotConflict("Current membership changed")
        if (cm and cm.generation, bm and bm.generation) != (p.current_generation, p.backup_generation) or (
            current,
            backup,
        ) != (r.current, r.backup):
            raise SnapshotConflict("Target changed")
        if p.source_type == "snapshot":
            _, _, primary, extras = json.loads(p.policy)
            snapshot = p.root.asset_id if p.root else None
            if (
                tuple(sorted(self.sources.managed(snapshot, primary, extras), key=lambda f: f.path))
                != p.files or self.sources.root != p.root
            ):
                raise SnapshotConflict("Producer changed")
        self.stage()

    def execute(self):
        r = self.record
        p = r.plan
        reserved = False

        try:
            if p.root:
                from .lineage import reference
                reference(self.assets._bucket, p.root.version, p.root.asset_id, add="delivery/" + r.operation_id)
            self.registry(r.operation_id)
            reserved = True
            if r.phase == "preparing":
                self.prepare()
            if r.phase == "staged":
                self.save("backup" if r.current and p.source_type != "rollback" else "publishing")
            if r.phase == "backup":
                self.verify_stage()
                self.install(True)
                self.save("publishing")
            if r.phase == "publishing":
                self.verify_stage()
                self.verify_backup()
                r.result = self.install()
                self.save("cleaning")
            if p.root:
                from .lineage import reference
                token = f"release/{self.bucket.bucket_name}/{p.target}"
                backup = r.current if r.current and p.source_type != "rollback" else r.backup
                for label, new, old in [(token, r.result, r.current), ("backup/" + token, backup, r.backup)]:
                    if getattr(new, "root", None):
                        reference(self.assets._bucket, new.root.version, new.root.asset_id, add=label)
                for label, new, old in [(token, r.result, r.current), ("backup/" + token, backup, r.backup)]:
                    if getattr(old, "root", None) and old.root != getattr(new, "root", None):
                        reference(self.assets._bucket, old.root.version, old.root.asset_id, remove=label)
                reference(self.assets._bucket, p.root.version, p.root.asset_id, remove="delivery/" + r.operation_id)
            self.cleanup()
            self.registry(r.operation_id, finish=True)
            r.owner = None
            self.save("completed")
            return self.info(r.result, bool(r.current or r.backup))
        except Exception as exc:
            r.owner = None
            if isinstance(exc, BackupIntegrityError):
                r.failure = "BACKUP_INTEGRITY_FAILED"
            if not reserved and isinstance(exc, ExecutionConflict):
                self.save()
                raise
            if r.phase == "preparing" and isinstance(
                exc,
                (
                    SnapshotConflict,
                    FileNotFoundError,
                    IntegrityError,
                    VersionMismatch,
                    ObjectNotFound,
                    InvalidArtifact,
                ),
            ):
                self.cleanup()
                if reserved:
                    self.registry(r.operation_id, finish=True, aborted=True)
                self.save("aborted")
                if p.root:
                    reference(self.assets._bucket, p.root.version, p.root.asset_id, remove="delivery/" + r.operation_id)
                raise
            self.save()
            raise OperationIncomplete(
                "Delivery interrupted", operation_id=r.operation_id, phase=r.phase, cause=exc
            ) from exc
