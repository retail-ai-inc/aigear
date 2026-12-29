"""Snapshot queries, registration and sealing over versioned bucket operations."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from aigear.management.manifest import AssetActionStatus
from aigear.management.asset_paths import release_prefix, local_member
from aigear.db.storage_common import file_digest, storage_call
import logging
from uuid import uuid4

from aigear.common.asset_context import RunOwnership, active_context
from aigear.common.schema.bucket_schema import ObjectNotFound, VersionMismatch
from aigear.db.bucket import LocalGCSMock, RealGCS
from aigear.management.asset_errors import (AssetError, ExecutionConflict, InvalidArtifact, OperationIncomplete,
                                          SnapshotConflict, SnapshotNotFound)
from aigear.management.asset_paths import identifier, local_asset_roots, manifest_key, snapshot_prefix, workspace_prefix
from aigear.management.artifact_validity import valid_step
from aigear.management.asset_operations import copy_members, verify_object
from aigear.management.manifest import (ArtifactObject, FixedManifest, ObjectExpectation, ObjectVersion,
    PendingOperation, ProductionIdentity, RetirementItem, RetirementResult, RestoreResult, SnapshotInfo, SnapshotManifest)
from aigear.management.managed_io import record_input

logger = logging.getLogger(__name__)
_UNSET = object()


def _step_identity(step):
    value = step.model_dump(mode='json')
    value['outputs'] = sorted([{k: v for k, v in output.items() if k != 'generation'}
                               for output in value['outputs']], key=lambda output: output['path'])
    return value


@dataclass(frozen=True)
class SkippedAction:
    pipeline_version: str
    run_id: str | None = None
    target: str | None = None
    keep_latest: int | None = None
    dry_run: bool = False
    status = AssetActionStatus.SKIPPED
    reason: str = "local_mode"
    release_uri = backup_uri = source_pipeline_version = target_uri = operation_status = operation_id = None
    files: list = field(default_factory=list)
    retained: list = field(default_factory=list)
    planned: list = field(default_factory=list)
    retired: list = field(default_factory=list)
    incomplete: list = field(default_factory=list)


class Assets:
    def __init__(self, pipeline_version, *, project_id=None, bucket_name=None, bucket_on=None, release_bucket_name=None):
        self.pipeline_version = identifier(pipeline_version)
        self.project_dir = Path.cwd()
        self._client = None
        self._settings = None
        self._release_client = None
        self._release_name = release_bucket_name
        if bucket_name is None:
            from aigear.common.config import AppConfig
            config = AppConfig.aigear()
            self._settings = config.gcp.bucket
            if self._release_name is None:
                self._release_name = self._settings.release_bucket.bucket_name
            bucket_name = self._settings.train_bucket.bucket_name
            if project_id is None:
                project_id = config.gcp.gcp_project_id
            if bucket_on is None:
                bucket_on = self._settings.on
        self.project_id, self.bucket_name = project_id, bucket_name
        self.bucket_on = True if bucket_on is None else bucket_on

    @classmethod
    def _from_bucket(cls, pipeline_version, bucket):
        result = cls.__new__(cls)
        result.pipeline_version, result._client = pipeline_version, bucket
        result.project_dir = Path.cwd()
        result.project_id, result.bucket_name = bucket.project_id, bucket.bucket_name
        result.bucket_on = not getattr(bucket, "managed", False)
        result._settings = None
        result._release_client = None
        result._release_name = None
        return result

    @property
    def _release_bucket(self):
        if self._release_client is None:
            if self._release_name is None:
                raise ValueError('release_bucket_name is required with an explicit bucket binding')
            self._release_client = (RealGCS(self.project_id, self._release_name) if self.bucket_on else
                LocalGCSMock(self.project_id, local_asset_roots(self.project_dir, self._release_name, self.pipeline_version)))
        return self._release_client

    def _skip(self, operation, **kwargs):
        logger.info("asset_action_skipped", extra=dict(operation=operation, pipeline_version=self.pipeline_version,
                                                      backend="LocalGCSMock", reason="local_mode"))
        return SkippedAction(self.pipeline_version, **kwargs)

    def _with_terminal_recovery(self, action):
        try:
            result = action()
        except ValueError:
            raise
        except Exception:
            try:
                self._finish_finalizing()
            except Exception:
                logger.warning('asset_terminal_recovery_incomplete', extra={'pipeline_version': self.pipeline_version})
            raise
        self._finish_finalizing()
        return result

    def _finish_finalizing(self):
        if self._client is None or active_context(required=False) is not None:
            return
        ownership = RunOwnership(self._client, self.pipeline_version)
        workspace, _ = ownership.read()
        execution = workspace.execution
        if (execution and execution.status == 'finalizing' and workspace.pending_operation is None
                and workspace.pending_step is None):
            if execution.terminal_status not in {'succeeded', 'failed'}:
                raise OperationIncomplete('Run finalization has no fixed outcome', phase='finalize')
            ownership.finalize(execution.run_id, execution.owner_token, execution.current_step, execution.step_attempt_token,
                               succeeded=execution.terminal_status == 'succeeded', seal=self._seal_run)

    @property
    def _bucket(self):
        if self._client is None:
            context = active_context(required=False)
            roots = None if self.bucket_on else local_asset_roots(self.project_dir, self.bucket_name, self.pipeline_version)
            if context:
                client = context.ownership.bucket
                expected = self.bucket_name if self.bucket_on else roots.bucket
                if (context.ownership.pipeline_version != self.pipeline_version
                        or str(client.bucket_name) != str(expected)
                        or isinstance(client, LocalGCSMock) == self.bucket_on):
                    raise ExecutionConflict("Active context belongs to another workspace", phase="context")
                return client
            self._client = RealGCS(self.project_id, self.bucket_name) if self.bucket_on else LocalGCSMock(self.project_id, roots)
        return self._client

    def _ownership(self):
        context = active_context(required=False)
        if context:
            bucket = context.ownership.bucket
            if (context.ownership.pipeline_version != self.pipeline_version or type(bucket) is not type(self._bucket)
                    or str(bucket.bucket_name) != str(self._bucket.bucket_name)):
                raise ExecutionConflict('Active context belongs to another workspace', phase='operation')
            return context.ownership
        return RunOwnership(self._bucket, self.pipeline_version)

    def _query_batch(self, read, items):
        if not self.bucket_on or len(items) < 2:
            return [read(item) for item in items]
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(read, items))

    def _snapshots(self, locations=('assets',)):
        if self._local_store_absent():
            return []
        bucket = self._bucket
        def read(meta):
            payload = (bucket._read_listed(meta) if hasattr(bucket, "_read_listed")
                       else bucket.read_bytes(meta.name, generation=meta.generation))
            snapshot = SnapshotManifest.from_json(payload)
            expected = manifest_key(snapshot_prefix(snapshot.location, snapshot.pipeline_version,
                                                    snapshot.run_id, snapshot.run_started_at))
            if snapshot.pipeline_version != self.pipeline_version or meta.name != expected:
                raise SnapshotConflict('Snapshot identity differs from its location', phase='query')
            return meta, snapshot
        found = []
        for location in locations:
            if location == 'trash' and not self._trash_enabled():
                continue
            found.extend(meta for meta in bucket.list_metadata(f'{location}/{self.pipeline_version}/')
                         if meta.name.endswith('/manifest.json'))
        return self._query_batch(read, found)

    def _local_store_absent(self):
        return (self._client is None and not self.bucket_on
                and not local_asset_roots(self.project_dir, self.bucket_name, self.pipeline_version).bucket.exists())

    def _trash_enabled(self):
        return self._settings is None or self._settings.train_bucket.trash_retention_days is not None

    def _info(self, snapshot, *, operation=None):
        operation = operation or snapshot.pending_operation
        prefix = snapshot_prefix(snapshot.location, snapshot.pipeline_version, snapshot.run_id, snapshot.run_started_at)
        phase = operation.phase if operation else 'idle'
        return SnapshotInfo(pipeline_version=self.pipeline_version, run_id=snapshot.run_id, location=snapshot.location,
            sealed_at=snapshot.sealed_at, members=tuple(f.path for f in snapshot.committed_files()),
            uri=(f'gs://{self.bucket_name}/{prefix}' if self.bucket_on else str(local_member(self._bucket.bucket_path, prefix))), registered_at=snapshot.registered_at,
            included_steps=snapshot.included_steps, sealed=snapshot.sealed, committed=snapshot.committed,
            integrity_status='unverified', operation_status=phase if phase in {'idle', 'preparing', 'copying', 'moving', 'cleaning', 'incomplete', 'completed'} else 'incomplete',
            operation_id=operation.operation_id if operation else None,
            sources={name: ProductionIdentity(producer_run_id=step.producer_run_id,
                     producer_step_revision=step.producer_step_revision) for name, step in snapshot.steps.items()})

    def list(self, *, include_trash=False, tags=None):
        from .registration import Registration, validate
        tags = validate("", {}, {} if tags is None else tags)["tags"]
        values = self._logical_snapshots()
        selected = [(s,op) for _,s,op in values if s.committed and s.sealed and (include_trash or (s.location=='assets' and not op))]
        if not selected:
            return []
        selected.sort(key=lambda item: (item[0].sealed_at or item[0].registered_at, item[0].run_id), reverse=True)
        roots = {"trash" if s.location=="trash" else "runtime" for s,_ in selected}
        index = {m.name:m for root in roots for m in self._bucket.list_metadata(
            f"{root}/registrations/{self.pipeline_version}/")}
        records = [Registration(self, s.run_id, s.location) for s,_ in selected]
        def load(item):
            record, (snapshot, _) = item
            return record.load(snapshot, index)
        rows = self._query_batch(load, list(zip(records,selected)))
        results = []
        for (snapshot,operation),data in zip(selected,rows):
            if not data and operation and operation.kind in ("retire", "restore"):
                other = "assets" if snapshot.location == "trash" else "trash"
                data = Registration(self, snapshot.run_id, other).load(snapshot)
            info = self._info(snapshot, operation=operation).model_copy(update=data)
            if tags.items() <= info.tags.items():
                results.append(info)
        return results

    def _logical_snapshots(self):
        from aigear.management.snapshot_transfer import _same_members
        values = self._snapshots(('assets', 'trash') if self.bucket_on else ('assets',))
        runs = {}
        for meta, snapshot in values:
            runs.setdefault(snapshot.run_id, []).append((meta, snapshot))
        result = []
        for copies in runs.values():
            if len(copies) == 1:
                meta, snapshot = copies[0]
                result.append((meta, snapshot, snapshot.pending_operation))
                continue
            operations = [snapshot.pending_operation for _, snapshot in copies if snapshot.pending_operation]
            if (len(copies) != 2 or not operations or len({op.operation_id for op in operations}) != 1
                    or any(op.kind not in {'retire', 'restore'} for op in operations)):
                raise SnapshotConflict('Conflicting snapshot copies', phase='query')
            operation = operations[0]
            keys = {meta.name for meta, _ in copies}
            if keys != {operation.source.object.key, operation.expected_targets[-1].key}:
                raise SnapshotConflict('Snapshot locations differ from fixed migration', phase='query')
            for _, snapshot in copies:
                if snapshot.committed and not _same_members(snapshot, operation.source.manifest):
                    raise SnapshotConflict('Snapshot migration copies disagree', phase='query')
            target = next((value for value in copies if value[0].name == operation.expected_targets[-1].key and value[1].committed), None)
            meta, snapshot = target or next(value for value in copies if value[0].name == operation.source.object.key)
            result.append((meta, snapshot, operation))
        if result:
            workspace, _ = RunOwnership(self._bucket, self.pipeline_version).read()
            current = workspace.pending_operation
            if current:
                source = current.source.manifest
                run_id = source.run_id if isinstance(source, SnapshotManifest) else source.last_run_id
                result = [(meta, snapshot, current if snapshot.run_id == run_id else operation)
                          for meta, snapshot, operation in result]
        from .lineage import check_protection
        for _, snapshot, operation in result:
            if not operation and snapshot.sealed and snapshot.committed and snapshot.location == "assets":
                check_protection(self._bucket, snapshot)
        return result

    def _begin_transfer(self, meta, snapshot, *, kind='retire', target=None):
        from aigear.management.artifact_validity import valid_step
        from .registration import Registration
        Registration(self, snapshot.run_id, snapshot.location).load(snapshot)
        ownership = self._ownership()
        workspace, generation = ownership.read()
        self._check_retirement_run(workspace)
        if workspace.reader_tokens:
            raise ExecutionConflict('Workspace has active readers', phase='transfer')
        if workspace.pending_operation:
            raise OperationIncomplete('Another workspace operation is pending', phase='transfer')
        if active_context(required=False) is None and workspace.execution and workspace.execution.status in {'running', 'waiting', 'finalizing'}:
            raise ExecutionConflict('Workspace is owned by an active run', phase='transfer')
        if not snapshot.sealed or not snapshot.committed or snapshot.pending_operation:
            raise InvalidArtifact('Only complete sealed snapshots can be transferred', phase='transfer')
        source_prefix = meta.name.rsplit('/', 1)[0]
        for name in snapshot.steps:
            valid_step(snapshot, name, self._bucket, source_prefix)
        if self._bucket.get_metadata(meta.name).generation != meta.generation:
            raise SnapshotConflict('Snapshot changed before transfer', phase='transfer')
        location = 'trash' if kind == 'retire' else 'assets'
        prefix = snapshot_prefix(location, self.pipeline_version, snapshot.run_id, snapshot.run_started_at)
        previous_target = None
        target_versions = {}
        if kind == 'restore':
            from aigear.management.snapshot_transfer import _same_members
            try:
                target_meta = self._bucket.get_metadata(manifest_key(prefix))
                target_snapshot = SnapshotManifest.from_json(self._bucket.read_bytes(target_meta.name, generation=target_meta.generation))
            except ObjectNotFound:
                target_meta = target_snapshot = None
            if target_snapshot:
                if (target_snapshot.pending_operation or not target_snapshot.committed or not _same_members(target_snapshot, snapshot)
                        or target_meta.custom_time is not None or target_snapshot.retired_at is not None):
                    raise SnapshotConflict('Existing restore destination disagrees with source', phase='restore')
                for name in target_snapshot.steps:
                    try:
                        valid_step(target_snapshot, name, self._bucket, prefix)
                    except InvalidArtifact as exc:
                        raise SnapshotConflict('Existing restore destination is incomplete', phase='restore', cause=exc) from exc
                for member in target_snapshot.committed_files():
                    info = self._bucket.get_metadata(f'{prefix}/{member.path}')
                    if info.custom_time is not None:
                        raise SnapshotConflict('Existing assets destination has trash retention metadata', phase='restore')
                    target_versions[member.path] = member.generation
                previous_target = FixedManifest(object=ObjectVersion(key=target_meta.name, generation=target_meta.generation), manifest=target_snapshot)
        operation = PendingOperation(operation_id=uuid4().hex, kind=kind, phase='preparing', target=target,
            started_at=datetime.now(timezone.utc), source=FixedManifest(object=ObjectVersion(key=meta.name, generation=meta.generation), manifest=snapshot),
            previous_targets=[previous_target] if previous_target else [],
            expected_targets=[ObjectExpectation(key=f'{prefix}/{member.path}', generation=target_versions.get(member.path)) for member in snapshot.committed_files()]
                             + [ObjectExpectation(key=manifest_key(prefix), generation=previous_target.object.generation if previous_target else None)])
        workspace.pending_operation = operation
        ownership._write(workspace, generation, 'transfer-preparing')
        return operation

    def _resume_transfer(self, operation):
        from aigear.management.snapshot_transfer import resume_transfer
        fields = {'operation_id': operation.operation_id, 'phase': operation.phase,
                  'pipeline_version': self.pipeline_version, 'run_id': operation.source.manifest.run_id}
        logger.info('asset_transfer_started', extra=fields)
        try:
            from .lineage import reference
            run = operation.source.manifest.run_id
            if operation.kind == "retire":
                try:
                    reference(self._bucket, self.pipeline_version, run, transition=("assets", "trash"))
                except SnapshotConflict:
                    state = reference(self._bucket, self.pipeline_version, run)
                    if state["status"] == "assets" and state["holders"] and operation.phase == "preparing":
                        self._clear_operation(operation)
                    raise
            result = resume_transfer(self, operation)
        except Exception:
            logger.warning('asset_transfer_incomplete', extra={**fields, 'phase': operation.phase})
            raise
        logger.info('asset_transfer_completed', extra={**fields, 'phase': 'completed'})
        return result

    def _check_lifecycle(self):
        from aigear.infrastructure.gcp.bucket import merge_trash_lifecycle
        rules = self._bucket.get_lifecycle().rules
        if merge_trash_lifecycle(rules, 1) != rules:
            raise SnapshotConflict("Remove legacy trash deletion before maintenance", phase="lifecycle")

    _keep_latest = None
    _retirement_run_id = None

    def _check_retirement_run(self, workspace):
        if self._retirement_run_id is None:
            return
        run = workspace.execution
        if (not run or run.run_id != self._retirement_run_id or run.status != "succeeded"
                or workspace.pending_operation or workspace.pending_step):
            raise ExecutionConflict("Workspace changed before automatic retirement", phase="retire")

    def set_keep_latest(self, count):
        """Override the active run, or this handle for standalone maintenance. None resets."""
        if count is not None:
            RetirementResult(keep_latest=count, dry_run=False)
        context = active_context(required=False)
        if context is None:
            self._keep_latest = count
        else:
            self._ownership()  # Reject a cross-workspace override.
            context.keep_latest = count if count is not None else context.configured_keep_latest

    def retire(self, keep_latest=_UNSET, *, dry_run=False):
        """Move older snapshots to trash. Omission uses the run or bucket policy."""
        if keep_latest is _UNSET:
            context = active_context(required=False)
            if context is not None:
                self._ownership()
                keep_latest = context.keep_latest
            else:
                keep_latest = self._keep_latest
                if keep_latest is None and self._settings is not None:
                    keep_latest = getattr(self._settings.train_bucket, "keep_latest", None)
            if keep_latest is None:
                return SkippedAction(self.pipeline_version, dry_run=dry_run, reason="retention_disabled")
        RetirementResult(keep_latest=keep_latest, dry_run=dry_run)
        if not self.bucket_on:
            return self._skip("retire", keep_latest=keep_latest, dry_run=dry_run)
        if dry_run:
            return self._retire(keep_latest, dry_run=dry_run)
        self._check_lifecycle()
        if self._retirement_run_id is not None:
            return self._retire(keep_latest)
        return self._with_terminal_recovery(lambda: self._retire(keep_latest, dry_run=dry_run))

    def _retire(self, keep_latest, *, dry_run=False):
        result = RetirementResult(keep_latest=keep_latest, dry_run=dry_run)
        if not self._trash_enabled():
            raise InvalidArtifact('Trash retention is disabled by the bucket configuration', phase='retire')
        if self._local_store_absent():
            return result
        ownership = self._ownership()
        try:
            workspace, _ = ownership.read()
        except ExecutionConflict as exc:
            if not dry_run or not isinstance(exc.cause, (ObjectNotFound, VersionMismatch)):
                raise
            result.incomplete.append(RetirementItem(
                uri=f'gs://{self.bucket_name}/{ownership.key}',
                reason='workspace changed during retirement preview',
            ))
            return result
        self._check_retirement_run(workspace)
        operation = workspace.pending_operation
        if operation:
            if (not dry_run and active_context(required=False) is None and workspace.execution
                    and workspace.execution.status in {'running', 'waiting'}):
                raise ExecutionConflict('An active workflow owns the pending operation', phase='retire')
            source = operation.source.manifest
            run_id = source.run_id if isinstance(source, SnapshotManifest) else None
            blocked = RetirementItem(run_id=run_id, uri=f'gs://{self.bucket_name}/{operation.source.object.key}',
                                     reason=f'pending {operation.kind} operation', operation_id=operation.operation_id)
            if dry_run:
                result.incomplete.append(blocked)
            elif operation.kind == 'retire':
                try:
                    completed = self._resume_transfer(operation)
                    result.retired.append(RetirementItem(run_id=completed.run_id, uri=self._info(completed).uri,
                                                        reason='retired', operation_id=operation.operation_id))
                except Exception as exc:
                    result.incomplete.append(blocked)
                    raise OperationIncomplete('Retirement reconciliation is incomplete', operation_id=operation.operation_id,
                        phase=operation.phase, cause=exc, partial_result=result) from exc
            else:
                result.incomplete.append(blocked)
                raise OperationIncomplete('Another operation must finish before retirement', operation_id=operation.operation_id,
                                          phase=operation.phase, partial_result=result)
        workspace, _ = ownership.read()
        protected = workspace.execution.run_id if workspace.execution and workspace.execution.status in {'running', 'waiting', 'finalizing'} else None
        snapshots = sorted([value for value in self._logical_snapshots() if value[1].location == 'assets' and value[1].committed],
                           key=lambda value: (value[1].sealed_at or value[1].registered_at, value[1].run_id), reverse=True)
        planned = []
        for index, (meta, snapshot, pending) in enumerate(snapshots):
            item = RetirementItem(run_id=snapshot.run_id, uri=self._info(snapshot).uri,
                                  reason='active' if snapshot.run_id == protected or not snapshot.sealed else 'recent')
            from .lineage import reference
            holders = reference(self._bucket, self.pipeline_version, snapshot.run_id)["holders"]
            item.owned_bytes = sum(o.size for o in snapshot.committed_files())
            item.holders = holders
            if holders:
                item.reason = "protected: " + ", ".join(holders)
                result.retained.append(item)
            elif index < keep_latest or snapshot.run_id == protected or not snapshot.sealed:
                result.retained.append(item)
            elif pending:
                result.incomplete.append(item.model_copy(update={'reason': 'pending operation', 'operation_id': pending.operation_id}))
            else:
                item.reason = 'retention limit'
                result.planned.append(item)
                planned.append((meta, snapshot, item))
        if dry_run:
            if protected and active_context(required=False) is None:
                result.incomplete.extend(item.model_copy(update={'reason': 'workspace occupied'}) for _, _, item in planned)
            return result
        if result.incomplete:
            raise OperationIncomplete('Pending snapshots prevent retirement', phase='plan', partial_result=result)
        for meta, snapshot, item in planned:
            operation = None
            try:
                operation = self._begin_transfer(meta, snapshot)
                completed = self._resume_transfer(operation)
                result.retired.append(RetirementItem(run_id=completed.run_id, uri=self._info(completed).uri,
                                                    reason='retired', operation_id=operation.operation_id))
            except Exception as exc:
                result.incomplete.append(item.model_copy(update={'reason': 'retirement incomplete',
                    'operation_id': operation.operation_id if operation else None}))
                raise OperationIncomplete('Retirement is incomplete', operation_id=operation.operation_id if operation else None,
                    phase=operation.phase if operation else 'acquire', cause=exc, partial_result=result) from exc
        return result

    def purge_trash(self, *, older_than_days, dry_run=True):
        from .purge import purge
        if type(older_than_days) is not int or older_than_days < 1 or type(dry_run) is not bool:
            raise ValueError("Expected positive retention days and boolean dry_run")
        if not self.bucket_on:
            return self._skip("purge", dry_run=dry_run)
        return purge(self, older_than_days, dry_run)

    def restore(self, run_id, *, target='assets'):
        if not self.bucket_on:
            identifier(run_id)
            if target not in {"assets", "running"}:
                raise ValueError("Restore target must be assets or running")
            return self._skip("restore", run_id=run_id, target=target)
        return self._with_terminal_recovery(lambda: self._restore(run_id, target=target))

    def _restore(self, run_id, *, target='assets'):
        identifier(run_id)
        if target not in {'assets', 'running'}:
            raise ValueError('Restore target must be assets or running')
        if target == 'assets' and not self._trash_enabled():
            raise InvalidArtifact('Trash retention is disabled by the bucket configuration', phase='restore')
        ownership = self._ownership()
        workspace, generation = ownership.read()
        if workspace.reader_tokens:
            raise ExecutionConflict('Workspace has active readers', phase='restore')
        operation = workspace.pending_operation
        if operation:
            if (active_context(required=False) is None and workspace.execution
                    and workspace.execution.status in {'running', 'waiting'}):
                raise ExecutionConflict('An active workflow owns the pending restore', phase='restore')
            if operation.kind != 'restore' or operation.source.manifest.run_id != run_id or operation.target != target:
                raise SnapshotConflict('Pending restore has a different source or target', phase='restore')
        else:
            if (workspace.execution and workspace.execution.status in {'running', 'waiting', 'finalizing'}
                    and (target == 'running' or active_context(required=False) is None)):
                raise ExecutionConflict('An active or waiting run prevents restoration', phase='restore')
            if (target == 'running' and workspace.restored_from and workspace.restored_from.run_id == run_id
                    and not workspace.execution and not workspace.last_run_id):
                for name in workspace.steps:
                    valid_step(workspace, name, self._bucket, workspace_prefix(self.pipeline_version))
                return self._restore_result(run_id, target, workspace.restored_from.operation_id)
            matches = [(meta, snapshot) for meta, snapshot in self._snapshots(('assets' if target == 'running' else 'trash',)) if snapshot.run_id == run_id]
            if not matches:
                if target == 'running' and workspace.restored_from and workspace.restored_from.run_id == run_id:
                    if workspace.last_run_id is not None or workspace.execution is not None:
                        raise SnapshotConflict('A newer run prevents replay of an old restore', phase='restore')
                    for name, step in workspace.steps.items():
                        if step.outputs:
                            valid_step(workspace, name, self._bucket, workspace_prefix(self.pipeline_version))
                    return self._restore_result(run_id, target, workspace.restored_from.operation_id)
                if target == 'assets':
                    if workspace.restored_from and workspace.restored_from.run_id == run_id:
                        raise SnapshotConflict('The completed restore targeted running', phase='restore')
                    existing = [(meta, snapshot) for meta, snapshot in self._snapshots() if snapshot.run_id == run_id]
                    if len(existing) == 1 and existing[0][0].metadata.get('aigear_operation'):
                        meta, snapshot = existing[0]
                        for name in snapshot.steps:
                            valid_step(snapshot, name, self._bucket, meta.name.rsplit('/', 1)[0])
                        return self._restore_result(run_id, target, meta.metadata['aigear_operation'], snapshot)
                raise SnapshotNotFound('Trash snapshot run was not found', phase='restore')
            if len(matches) != 1:
                raise SnapshotConflict('Multiple trash sources disagree', phase='restore')
            meta, snapshot = matches[0]
            if target == "running":
                from .lineage import check_protection
                from .registration import Registration
                check_protection(self._bucket, snapshot)
                Registration(self, run_id).load(snapshot)
            if target == 'assets':
                operation = self._begin_transfer(meta, snapshot, kind='restore', target='assets')
            else:
                if not snapshot.committed or not snapshot.sealed or snapshot.pending_operation:
                    raise InvalidArtifact('Restore requires a complete sealed source', phase='restore')
                for name in snapshot.steps:
                    valid_step(snapshot, name, self._bucket, meta.name.rsplit('/', 1)[0])
                if workspace.execution:
                    from .pipeline_runtime import archive
                    archive(self._bucket, workspace)
                previous = {member.path: member for member in workspace.committed_files()}
                expected = {}
                for member in [*workspace.committed_files(), *snapshot.committed_files()]:
                    key = f'{workspace_prefix(self.pipeline_version)}/{member.path}'
                    try:
                        actual = self._bucket.get_metadata(key)
                    except ObjectNotFound:
                        expected[key] = None
                        continue
                    if member.path not in previous or actual.generation != previous[member.path].generation:
                        raise SnapshotConflict('Running destination contains an unowned version', phase='restore')
                    expected[key] = actual.generation
                operation = PendingOperation(operation_id=uuid4().hex, kind='restore', target='running', phase='preparing',
                    started_at=datetime.now(timezone.utc), source=FixedManifest(object=ObjectVersion(key=meta.name, generation=meta.generation), manifest=snapshot),
                    previous_targets=[FixedManifest(object=ObjectVersion(key=ownership.key, generation=generation), manifest=workspace.model_copy(deep=True))] if generation != '0' else [],
                    expected_targets=[ObjectExpectation(key=key, generation=expected[key])
                        for key in [f'{workspace_prefix(self.pipeline_version)}/{member.path}' for member in snapshot.committed_files()]]
                                     + [ObjectExpectation(key=ownership.key, generation=generation if generation != '0' else None)])
                workspace.pending_operation = operation
                ownership._write(workspace, generation, 'restore-preparing')
        try:
            if target == 'assets':
                snapshot = self._resume_transfer(operation)
                return self._restore_result(run_id, target, operation.operation_id, snapshot)
            from aigear.management.running_restore import resume_running_restore
            resume_running_restore(self, operation)
            return self._restore_result(run_id, target, operation.operation_id)
        except Exception as exc:
            raise OperationIncomplete('Restoration is incomplete', operation_id=operation.operation_id,
                phase=operation.phase, cause=exc, partial_result=self._restore_result(run_id, target, operation.operation_id,
                    operation.source.manifest, operation_status='incomplete')) from exc

    def _restore_result(self, run_id, target, operation_id, snapshot=None, *, operation_status='completed'):
        prefix = workspace_prefix(self.pipeline_version) if target == 'running' or snapshot is None else snapshot_prefix(
            'assets', self.pipeline_version, snapshot.run_id, snapshot.run_started_at)
        return RestoreResult(pipeline_version=self.pipeline_version, run_id=run_id, target=target,
            target_uri=f'gs://{self.bucket_name}/{prefix}', operation_status=operation_status, operation_id=operation_id)

    def get(self, run_id):
        identifier(run_id)
        matches = [value for value in self.list() if value.run_id == run_id]
        if not matches:
            raise SnapshotNotFound('Snapshot run was not found', phase='query')
        return matches[0]

    @staticmethod
    def record_input(name, *, uri=None, version=None):
        return record_input(name, uri=uri, version=version)

    def _persist_operation(self, operation):
        ownership = RunOwnership(self._bucket, self.pipeline_version)
        current, generation = ownership.read()
        if current.pending_operation is None or current.pending_operation.operation_id != operation.operation_id:
            raise ExecutionConflict('Workspace operation changed', operation_id=operation.operation_id, phase='progress')
        if current.pending_operation.progress_revision != operation.progress_revision:
            raise ExecutionConflict('Workspace operation progress changed', operation_id=operation.operation_id, phase='progress')
        next_revision = operation.progress_revision + 1
        current.pending_operation = operation.model_copy(update={'progress_revision': next_revision}, deep=True)
        ownership._write(current, generation, 'operation-progress')
        operation.progress_revision = next_revision

    def _clear_operation(self, operation):
        ownership = RunOwnership(self._bucket, self.pipeline_version)
        current, generation = ownership.read()
        if current.pending_operation is None:
            return
        if (current.pending_operation.operation_id, current.pending_operation.progress_revision) != (
                operation.operation_id, operation.progress_revision):
            raise ExecutionConflict('Workspace operation changed', phase='complete')
        if operation.kind == "register" and operation.phase == "cleaning" and not operation.previous_targets:
            from .lineage import protect
            source = operation.source.manifest
            protect(self._bucket, source.steps.values(), f"snapshot/{self.pipeline_version}/{source.last_run_id}", release=True)
        if operation.kind == "restore" and operation.target == "assets":
            from .lineage import reference
            reference(self._bucket, self.pipeline_version, operation.source.manifest.run_id, transition=("trash", "assets"))
        current.pending_operation = None
        ownership._write(current, generation, 'operation-complete')

    @staticmethod
    def _is_complete_run(manifest):
        run = manifest.execution
        if not run or manifest.last_run_id != run.run_id:
            return False
        requested = manifest.runtime.requested_steps
        if not requested or run.training_step not in requested or run.training_step not in run.output_steps:
            return False
        prefix = requested[:requested.index(run.training_step) + 1]
        if run.committed_steps[:len(prefix)] != prefix:
            return False
        return all(name in manifest.steps and manifest.steps[name].producer_run_id == run.run_id
                   and manifest.steps[name].status == "succeeded" and manifest.steps[name].outputs
                   for name in prefix if name in run.output_steps)

    @staticmethod
    def _registration_steps(manifest):
        from .manifest import ManagedInput
        run = manifest.execution
        prefix = run.committed_steps[:run.committed_steps.index(run.training_step) + 1]
        needed = set(prefix).intersection(run.output_steps)
        queue = list(needed)
        while queue:
            record = manifest.steps.get(queue.pop())
            if not record:
                raise InvalidArtifact("Missing production record", phase="register")
            for edge in record.inputs:
                if isinstance(edge, ManagedInput) and edge.step_name not in needed:
                    needed.add(edge.step_name)
                    queue.append(edge.step_name)
        return {name: step for name, step in manifest.steps.items() if name in needed}

    def recover_manual_snapshots(self, *, confirm_stopped=None):
        """Reconcile interrupted imports. The optional callback receives (asset_id, executor)."""
        from .manual_snapshot import recover_manual
        return recover_manual(self, confirm_stopped=confirm_stopped)

    def register_snapshot(self, *, files=None, directory=None, description=None, metrics=None, tags=None):
        """Seal pipeline outputs, or import a logical-path mapping or category directory."""
        from .registration import validate
        data = None
        if description is not None or metrics is not None or tags is not None:
            data = validate("" if description is None else description,
                            {} if metrics is None else metrics, {} if tags is None else tags)
        if files is not None or directory is not None:
            from .manual_snapshot import register_manual
            return register_manual(self, files, directory, data)
        if self.bucket_on:
            return self._with_terminal_recovery(lambda: self._register(data))
        try:
            return self._register(data)
        except Exception as exc:
            current, _ = self._ownership().read()
            pending = current.pending_operation
            if (pending and pending.kind == "register" and pending.phase != "metadata"
                    and pending.operation_id == getattr(exc, "operation_id", None)):
                self._abort_registration(pending)
            raise

    def _register(self, data=None):
        from .registration import Registration
        ownership = self._ownership()
        manifest, generation = ownership.read()
        context = active_context(required=False)
        if manifest.reader_tokens:
            raise ExecutionConflict('Workspace has active readers', phase='register')
        if manifest.pending_operation:
            if manifest.pending_operation.kind != 'register':
                raise OperationIncomplete('Another workspace operation is pending', phase='register')
            if data is not None and data != manifest.pending_operation.registration_data:
                raise SnapshotConflict("Registration retry cannot change metadata")
            if context is None and manifest.execution and manifest.execution.status in {'running', 'waiting'}:
                raise ExecutionConflict('An active run owns pending registration', phase='register')
            return self._resume_register(manifest.pending_operation)
        execution = manifest.execution
        if execution is None or manifest.last_run_id != execution.run_id:
            raise SnapshotNotFound('No completed run to register', phase='register')
        original = manifest
        if context is not None:
            if context.step == execution.training_step:
                from .managed_io import training_source
                original, generation, manifest = training_source(context)
                execution = manifest.execution
            elif execution.status != "running" or not manifest.pending_step or manifest.pending_step.writes_started:
                raise ExecutionConflict("Register before writing non-training outputs", phase="register")
        elif execution.status in {'running', 'waiting', 'finalizing'}:
            raise ExecutionConflict('Registration requires a completed run', phase='register')
        if not self._is_complete_run(manifest):
            raise InvalidArtifact('Registration requires a complete successful prefix with committed training', phase='register')
        run_id = execution.run_id
        selected = self._registration_steps(manifest)
        manifest = manifest.model_copy(update={"steps": selected})
        prefix = snapshot_prefix('assets', self.pipeline_version, run_id, manifest.execution.run_started_at)
        key = manifest_key(prefix)
        try:
            meta = self._bucket.get_metadata(key)
            previous = SnapshotManifest.from_json(self._bucket.read_bytes(key, generation=meta.generation))
        except ObjectNotFound:
            meta, previous = None, None
        if not selected and previous is None:
            raise InvalidArtifact('Cannot register an empty workspace', phase='register')
        for name in selected:
            try:
                valid_step(manifest, name, self._bucket, workspace_prefix(self.pipeline_version))
            except InvalidArtifact as exc:
                if previous and name in previous.steps:
                    raise SnapshotConflict('Existing snapshot member is no longer valid', phase='register', cause=exc) from exc
                raise
        if previous:
            if not self.bucket_on:
                for group, root in ((manifest, workspace_prefix(self.pipeline_version)), (previous, prefix)):
                    for member in group.committed_files():
                        path = self._bucket._member(f"{root}/{member.path}")
                        with storage_call("register"):
                            if not path.is_file() or file_digest(path) != (member.size, member.crc32c):
                                raise SnapshotConflict("Registered content changed", phase="register")
            if previous.pending_operation or not previous.committed:
                raise OperationIncomplete('Snapshot has an unfinished operation', phase='register')
            for name, step in previous.steps.items():
                if name not in selected or _step_identity(selected[name]) != _step_identity(step):
                    raise SnapshotConflict('Existing snapshot member changed or disappeared', phase='register')
                try:
                    valid_step(previous, name, self._bucket, prefix)
                except InvalidArtifact as exc:
                    raise SnapshotConflict('Existing snapshot content is incomplete', phase='register', cause=exc) from exc
            if set(previous.steps) == set(selected):
                if context is None and not previous.sealed:
                    self._seal_run(manifest)
                    return self._register(data)
                record = Registration(self, run_id)
                _, existing = record.read()
                if existing and data is not None and existing["data"] != data:
                    raise SnapshotConflict("Conflicting registration metadata")
                if data is None or (existing and existing["identity"]):
                    return self._info(previous).model_copy(update=record.load(previous))
            elif previous.sealed:
                raise SnapshotConflict('Sealed snapshots cannot be appended', phase='register')
        added = [output for name, step in selected.items() if previous is None or name not in previous.steps for output in step.outputs]
        operation = PendingOperation(operation_id=uuid4().hex, kind='register', phase='preparing',
            registration_data=data,
            started_at=datetime.now(timezone.utc), source=FixedManifest(object=ObjectVersion(key=ownership.key, generation=generation), manifest=manifest.model_copy(deep=True)),
            previous_targets=[FixedManifest(object=ObjectVersion(key=key, generation=meta.generation), manifest=previous)] if previous else [],
            expected_targets=[ObjectExpectation(key=f'{prefix}/{output.path}', generation=None) for output in added]
                             + [ObjectExpectation(key=key, generation=meta.generation if meta else None)])
        if data and previous and previous.sealed:
            operation.phase = "metadata"
            operation.target_manifest_generation = meta.generation
        original.pending_operation = operation
        ownership._write(original, generation, 'register-preparing')
        if operation.phase == "metadata":
            return self._finish_registration(operation, previous, meta.generation)
        return self._resume_register(operation)

    def _finish_registration(self, operation, snapshot, generation):
        from .registration import Registration
        data = {}
        if operation.registration_data is not None:
            if not snapshot.sealed or not snapshot.committed or snapshot.pending_operation:
                raise OperationIncomplete("Snapshot not sealed", operation_id=operation.operation_id)
            if operation.phase != "metadata":
                operation.phase = "metadata"
                operation.target_manifest_generation = generation
                self._persist_operation(operation)
            record = Registration(self, snapshot.run_id)
            record.begin(operation.registration_data, operation.operation_id)
            data = record.finish(snapshot, generation)
        from .lineage import reference
        reference(self._bucket, self.pipeline_version, snapshot.run_id, create=True)
        self._clear_operation(operation)
        # Training may register its first sealed snapshot after finalization.
        source = operation.source.manifest
        if (self.bucket_on and active_context(required=False) is None and source.execution
                and source.execution.status == "succeeded" and self._trash_enabled()
                and source.execution.run_id == snapshot.run_id and not operation.previous_targets):
            count = self._keep_latest or source.execution.keep_latest
            if count is None and self._settings is not None:
                count = getattr(self._settings.train_bucket, "keep_latest", None)
            if count is not None:
                from .retention import retire_after_success
                retire_after_success(self._bucket, source, count)
        return self._info(snapshot).model_copy(update=data)

    def _resume_register(self, operation, *, sealing=False):
        source = operation.source.manifest
        run_id = source.last_run_id
        try:
            if not self._is_complete_run(source):
                self._abort_registration(operation)
                raise InvalidArtifact('Fixed registration source is not a complete successful run', phase='register')
            return self._continue_register(operation, sealing=sealing)
        except AssetError as exc:
            exc.operation_id = exc.operation_id or operation.operation_id
            exc.partial_result = exc.partial_result or {'run_id': run_id,
                'operation_id': operation.operation_id, 'phase': operation.phase}
            raise
        except Exception as exc:
            raise OperationIncomplete('Snapshot registration is incomplete', operation_id=operation.operation_id,
                phase=operation.phase, cause=exc, partial_result={'run_id': run_id}) from exc

    def _validate_register_source(self, operation):
        source = operation.source.manifest
        try:
            for name, step in source.steps.items():
                if step.outputs:
                    valid_step(source, name, self._bucket, workspace_prefix(self.pipeline_version))
        except InvalidArtifact as exc:
            self._abort_registration(operation)
            raise SnapshotConflict('Fixed registration source changed; owned candidates were removed',
                operation_id=operation.operation_id, phase='aborted', cause=exc) from exc

    def _abort_registration(self, operation):
        if operation.phase != 'cleaning':
            operation.phase = 'cleaning'
            self._persist_operation(operation)
        key = operation.expected_targets[-1].key
        try:
            meta = self._bucket.get_metadata(key)
        except ObjectNotFound:
            if operation.previous_targets:
                raise SnapshotConflict('Previous snapshot disappeared during cleanup', phase='abort')
            self._clear_operation(operation)
            return
        target = SnapshotManifest.from_json(self._bucket.read_bytes(key, generation=meta.generation))
        if target.pending_operation is None and operation.previous_targets:
            previous = operation.previous_targets[0].manifest
            if (target.run_id == previous.run_id and target.registered_at == previous.registered_at
                    and set(target.steps) == set(previous.steps)
                    and all(_step_identity(target.steps[name]) == _step_identity(step) for name, step in previous.steps.items())):
                self._clear_operation(operation)
                return
        if target.pending_operation is None or target.pending_operation.operation_id != operation.operation_id:
            raise SnapshotConflict('Cannot clean a changed snapshot manifest', phase='abort')
        progress = {item.target.key: item for item in operation.progress}
        for expected in operation.expected_targets[:-1]:
            try:
                member = self._bucket.get_metadata(expected.key)
            except ObjectNotFound:
                continue
            if member.metadata.get('aigear_operation') != operation.operation_id or (
                expected.key in progress and member.generation != progress[expected.key].target.generation):
                raise SnapshotConflict('Cannot clean an externally changed candidate', phase='abort')
            self._bucket.delete(expected.key, if_generation_match=member.generation)
        if operation.previous_targets:
            previous = operation.previous_targets[0].manifest.model_copy(deep=True)
            previous.revision = target.revision + 1
            previous.updated_at = datetime.now(timezone.utc)
            self._bucket.write_json(key, previous.model_dump(mode='json'), if_generation_match=meta.generation)
        else:
            self._bucket.delete(key, if_generation_match=meta.generation)
        self._clear_operation(operation)

    def _continue_register(self, operation, *, sealing=False):
        if operation.phase == 'cleaning':
            self._abort_registration(operation)
            raise SnapshotConflict('Registration was aborted after a source conflict', phase='aborted')
        source = operation.source.manifest
        execution = source.execution
        prefix = snapshot_prefix('assets', self.pipeline_version, execution.run_id, execution.run_started_at)
        key = manifest_key(prefix)
        previous = operation.previous_targets[0].manifest if operation.previous_targets else None
        selected = {name: step for name, step in source.steps.items() if step.outputs}
        try:
            target_meta = self._bucket.get_metadata(key)
            target = SnapshotManifest.from_json(self._bucket.read_bytes(key, generation=target_meta.generation))
        except ObjectNotFound:
            target_meta, target = None, None
        if operation.phase == "metadata":
            if not target or target.run_id != execution.run_id or not operation.registration_data:
                raise SnapshotConflict("Metadata target changed")
            if (operation.target_manifest_generation is not None
                    and target_meta.generation != operation.target_manifest_generation):
                raise SnapshotConflict("Metadata manifest generation changed")
            if operation.previous_targets and operation.previous_targets[0].manifest.sealed:
                if target_meta.generation != operation.previous_targets[0].object.generation:
                    raise SnapshotConflict("Sealed manifest changed")
            elif (target.source_revision != source.revision or set(target.steps) != set(selected)
                  or any(_step_identity(target.steps[name]) != _step_identity(step)
                         for name, step in selected.items())):
                raise SnapshotConflict("Registration source changed")
            for name in target.steps:
                valid_step(target, name, self._bucket, prefix)
            return self._finish_registration(operation, target, target_meta.generation)
        if target and target.pending_operation is None and target.committed and target.source_revision == source.revision:
            if set(target.steps) != set(selected) or any(_step_identity(target.steps[name]) != _step_identity(step) for name, step in selected.items()):
                raise SnapshotConflict('Committed retry differs from fixed registration', phase='register')
            for name in target.steps:
                valid_step(target, name, self._bucket, prefix)
            return self._finish_registration(operation, target, target_meta.generation)
        if target and target.pending_operation and target.pending_operation.operation_id == operation.operation_id:
            self._validate_register_source(operation)
        if target is None or target.pending_operation is None:
            expected = operation.expected_targets[-1].generation or '0'
            if (target_meta.generation if target_meta else '0') != expected:
                raise SnapshotConflict('Snapshot manifest changed', operation_id=operation.operation_id, phase='prepare')
            target = SnapshotManifest(pipeline_version=self.pipeline_version, revision=(previous.revision + 1 if previous else 0),
                updated_at=datetime.now(timezone.utc), run_id=execution.run_id, run_started_at=execution.run_started_at,
                registered_at=previous.registered_at if previous else operation.started_at,
                included_steps=previous.included_steps if previous else [], steps=previous.steps if previous else {},
                sealed=False, source_revision=source.revision, location='assets', committed=previous is not None, pending_operation=operation)
            target_meta = self._bucket.write_json(key, target.model_dump(mode='json'), if_generation_match=expected)
        elif target.pending_operation.operation_id != operation.operation_id:
            raise SnapshotConflict('Snapshot is owned by another operation', phase='register')
        self._validate_register_source(operation)
        operation.phase = 'copying'
        self._persist_operation(operation)
        added = [output for name, step in selected.items() if previous is None or name not in previous.steps for output in step.outputs]
        try:
            copies = copy_members(self._bucket, self._bucket, operation, added, workspace_prefix(self.pipeline_version), prefix, self._persist_operation)
        except Exception:
            self._validate_register_source(operation)
            raise
        self._validate_register_source(operation)
        steps = {name: step.model_copy(deep=True) for name, step in selected.items()}
        for name, step in steps.items():
            if previous and name in previous.steps:
                step.outputs = previous.steps[name].outputs
            else:
                step.outputs = [ArtifactObject(path=o.path, generation=copies[o.path].generation, size=o.size, crc32c=o.crc32c) for o in step.outputs]
        current, _ = RunOwnership(self._bucket, self.pipeline_version).read()
        if not current.pending_operation or (current.pending_operation.operation_id,
                current.pending_operation.progress_revision) != (operation.operation_id, operation.progress_revision):
            raise ExecutionConflict("Registration owner changed", phase="seal")
        from .lineage import protect
        protect(self._bucket, steps.values(), f"snapshot/{self.pipeline_version}/{execution.run_id}")
        target.steps, target.included_steps = steps, list(steps)
        target.committed, target.pending_operation = True, None
        target.metadata_required = operation.registration_data is not None
        target.sealed = True
        target.sealed_at = datetime.now(timezone.utc)
        target.revision += 1
        target.updated_at = datetime.now(timezone.utc)
        for member in target.committed_files():
            verify_object(self._bucket, f'{prefix}/{member.path}', member)
        target = SnapshotManifest.model_validate(target.model_dump())
        committed = self._bucket.write_json(key, target.model_dump(mode='json'), if_generation_match=target_meta.generation)
        return self._finish_registration(operation, target, committed.generation)

    def _seal_run(self, manifest):
        current, _ = RunOwnership(self._bucket, self.pipeline_version).read()
        if current.pending_operation:
            if current.pending_operation.kind != 'register':
                raise OperationIncomplete('Workspace operation prevents sealing', phase='seal')
            self._resume_register(current.pending_operation, sealing=True)
        for meta, snapshot in self._snapshots():
            if snapshot.run_id != manifest.execution.run_id:
                continue
            if snapshot.pending_operation or not snapshot.committed:
                raise OperationIncomplete('Snapshot registration is incomplete', phase='seal')
            prefix = meta.name.rsplit('/', 1)[0]
            for name in snapshot.steps:
                valid_step(snapshot, name, self._bucket, prefix)
            if not snapshot.sealed:
                snapshot.sealed = True
                snapshot.revision += 1
                snapshot.updated_at = datetime.now(timezone.utc)
                self._bucket.write_json(meta.name, snapshot.model_dump(mode='json'), if_generation_match=meta.generation)
