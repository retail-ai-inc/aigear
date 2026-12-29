"""Version-fenced cleanup. The workspace intent outlives the trash manifest."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from aigear.common.schema.bucket_schema import ObjectNotFound
from .asset_errors import ExecutionConflict, SnapshotConflict
from .lineage import protect, reference
from .manifest import FixedManifest, ObjectVersion, PendingOperation
from .registration import Registration


def purge(assets, days, dry_run):
    if not assets._trash_enabled():
        raise SnapshotConflict("Trash disabled")
    if not dry_run:
        assets._check_lifecycle()
    if assets._settings:
        days = max(days, assets._settings.train_bucket.trash_retention_days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    owner = assets._ownership()
    bucket = assets._bucket
    version = assets.pipeline_version
    result = dict(dry_run=dry_run, planned=[], deleted=[])
    while True:
        workspace, generation = owner.read()
        if workspace.reader_tokens or (workspace.execution and workspace.execution.status not in {"failed", "succeeded"}):
            raise ExecutionConflict("Purge requires idle workspace")
        op = workspace.pending_operation
        if op:
            if op.kind != "purge" or op.source.manifest.retired_at > cutoff:
                raise ExecutionConflict("Conflicting workspace operation")
            if dry_run:
                result["pending"] = op.operation_id
                return result
        else:
            for meta, snap in assets._snapshots(("trash",)):
                if not snap.retired_at or snap.retired_at > cutoff:
                    continue
                if not snap.sealed or not snap.committed or snap.pending_operation:
                    raise SnapshotConflict("Incomplete trash candidate")
                if reference(bucket, version, snap.run_id) != {"status": "trash", "holders": []}:
                    raise SnapshotConflict("Trash reference conflict")
                record = Registration(assets, snap.run_id, "trash")
                record.load(snap)
                sidecar, _ = record.read()
                prefix = meta.name.rsplit("/", 1)[0]
                members = [ObjectVersion(key=f"{prefix}/{m.path}", generation=m.generation)
                           for m in snap.committed_files()]
                if sidecar:
                    members.append(ObjectVersion(key=record.key, generation=sidecar.generation))
                fixed = ObjectVersion(key=meta.name, generation=meta.generation)
                result["planned"].append(snap.run_id)
                if dry_run:
                    continue
                op = PendingOperation(kind="purge", phase="cleaning", operation_id=uuid4().hex,
                                      source=FixedManifest(object=fixed, manifest=snap),
                                      expected_targets=[], cleanup_targets=members + [fixed])
                workspace.pending_operation = op
                owner._write(workspace, generation, "purge")
                break
            else:
                return result
        snap = op.source.manifest
        reference(bucket, version, snap.run_id, transition=("trash", "purging"))
        while op.cleanup_targets:
            item = op.cleanup_targets[0]
            fixed = op.source.object
            if item != fixed and bucket.get_metadata(fixed.key).generation != fixed.generation:
                raise SnapshotConflict("Trash manifest changed during purge")
            try:
                bucket.delete(item.key, if_generation_match=item.generation)
            except ObjectNotFound:
                pass
            op.cleanup_targets.pop(0)
            assets._persist_operation(op)
        protect(bucket, snap.steps.values(), f"snapshot/{version}/{snap.run_id}", release=True)
        assets._clear_operation(op)
        result["deleted"].append(snap.run_id)
