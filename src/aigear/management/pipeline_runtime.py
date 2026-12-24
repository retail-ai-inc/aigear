"""Run diagnostics and generation-bound recovery for managed workflows."""
import hashlib
import json
import os
import socket
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

import psutil

from aigear.common.asset_context import RunOwnership
from aigear.common.asset_runtime import training_bucket, seal_run
from aigear.common.config import AigearConfig
from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed
from aigear.db.bucket import LocalGCSMock
from aigear.management.artifact_validity import valid_step
from aigear.management.asset_errors import ExecutionConflict, OperationIncomplete
from aigear.management.asset_paths import identifier, workspace_prefix
from aigear.management.managed_io import cleanup_failed_step, reconcile_writes
from aigear.management.manifest import CloudExecutor, ProcessIdentity, RuntimePlan

TERMINAL = {"succeeded", "failed"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def process_identity():
    return ProcessIdentity(host=socket.gethostname(), boot=psutil.boot_time(),
                           pid=os.getpid(), created=psutil.Process().create_time())


def process_stopped(executor):
    """Return None when this host cannot establish the executor state."""
    if executor.host != socket.gethostname() or abs(executor.boot - psutil.boot_time()) > 1:
        return None
    try:
        return psutil.Process(executor.pid).create_time() != executor.created
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return None


def stopped(executor):
    return process_stopped(executor) is True


def summary(manifest):
    run = manifest.execution
    plan = manifest.runtime
    return dict(run_id=run.run_id, status=run.status, started_at=run.run_started_at.isoformat(),
                scope=plan.scope if plan else "unknown",
                requested_steps=plan.requested_steps if plan else run.requested_steps,
                committed_steps=run.committed_steps, current_step=run.current_step,
                attempt_no=plan.attempt_no if plan else None,
                **({"delivery_operations": run.delivery_operations} if run.delivery_operations else {}))


def read_summary(bucket, path):
    record = bucket.read_json(path)
    if record["status"] not in TERMINAL or record["run_id"] != path.split("/")[-2]:
        raise ExecutionConflict("Invalid history identity", phase="history")
    return {field: record[field] for field in (
        "run_id", "status", "started_at", "scope", "requested_steps", "committed_steps",
        "current_step", "attempt_no"
    )} | ({"delivery_operations": record["delivery_operations"]} if record.get("delivery_operations") else {})


def create_once(bucket, key, data):
    try:
        bucket.write_json(key, data, if_generation_match="0")
    except PreconditionFailed:
        if bucket.read_json(key) != data:
            raise ExecutionConflict("Conflicting runtime record", phase="archive")


def archive(bucket, manifest):
    run = manifest.execution
    if run.status not in TERMINAL:
        raise ExecutionConflict("Active run cannot be archived", phase="archive")
    key = f"runtime/{manifest.pipeline_version}/runs/{run.run_id}/summary.json"
    record = summary(manifest)
    if isinstance(manifest.runtime.executor, CloudExecutor):
        record["started_at"] = run.run_started_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    try:
        existing = read_summary(bucket, key)
    except ObjectNotFound:
        create_once(bucket, key, record)
    else:
        if existing != record:
            raise ExecutionConflict("Conflicting runtime summary", phase="archive")


def request_status(owner, run_id, plan):
    manifest, _ = owner.read()
    current = manifest.execution
    if current and current.run_id == run_id:
        if not manifest.runtime or manifest.runtime.request_ref != plan.request_ref or manifest.runtime.digest != plan.digest:
            raise ExecutionConflict("Request identity mismatch", phase="request")
        return current.status
    path = f"runtime/{owner.pipeline_version}/runs/{run_id}/summary.json"
    try:
        return read_summary(owner.bucket, path)["status"]
    except ObjectNotFound:
        return None


def acquire_local(owner, requested, expected, scope, fingerprint, key=None, replayable_steps=(), training_step="training"):
    run_id = uuid4().hex
    started = datetime.now(timezone.utc)
    if len(requested) != len(set(requested)):
        raise ValueError("Duplicate requested steps")
    if key is not None and (not key or not fingerprint):
        raise ValueError("Request key and immutable plan are required")
    if not fingerprint:
        return owner.acquire(run_id, started, requested_steps=requested, training_step=training_step, expected_steps=expected)
    if not isinstance(owner.bucket, LocalGCSMock):
        raise OperationIncomplete("Local process evidence requires local storage", phase="plan")
    plan = RuntimePlan(scope=scope, requested_steps=requested, digest=fingerprint,
                       executor=process_identity(), replayable_steps=list(replayable_steps))
    if key:
        plan.request_ref = digest(key)
        prefix = f"runtime/{owner.pipeline_version}"
        path = f"{prefix}/requests/{plan.request_ref}.json"
        record = dict(run_id=run_id, started_at=started.isoformat(), digest=fingerprint,
                      training_step=training_step, requested_steps=list(requested))
        try:
            owner.bucket.write_json(path, record, if_generation_match="0")
        except PreconditionFailed:
            record = owner.bucket.read_json(path)
            if (record["digest"] != fingerprint or record.get("training_step", "training") != training_step
                    or record.get("requested_steps", list(requested)) != list(requested)):
                raise ExecutionConflict("Request key reused with different plan", phase="request")
            run_id = identifier(record["run_id"])
            started = datetime.fromisoformat(record["started_at"])
            status = request_status(owner, run_id, plan)
            if status:
                return status
    try:
        return owner.acquire(run_id, started, plan=plan, training_step=training_step, expected_steps=expected)
    except ExecutionConflict:
        if key:
            status = request_status(owner, run_id, plan)
            if status:
                return status
        raise


def dispatch_receipt(bucket, manifest):
    plan = manifest.runtime
    if (not plan or not isinstance(plan.executor, CloudExecutor) or plan.executor.operation
            or manifest.execution.status in TERMINAL):
        return
    run = manifest.execution
    if not run.step_attempt_token:
        return
    attempt = hashlib.sha256(run.step_attempt_token.encode()).hexdigest()
    path = f"runtime/{manifest.pipeline_version}/runs/{run.run_id}/dispatch/{attempt}.json"
    try:
        receipt = CloudExecutor.model_validate(bucket.read_json(path))
    except ObjectNotFound:
        return
    if (receipt.project, receipt.vm_name, receipt.zones) != (
            plan.executor.project, plan.executor.vm_name, plan.executor.zones):
        raise ExecutionConflict("Dispatch receipt mismatch", phase="dispatch")
    plan.executor = receipt


def diagnose(manifest, generation, config=None):
    run = manifest.execution
    pending = manifest.pending_step
    operation = manifest.pending_operation
    data = summary(manifest) if run else dict(status="idle", run_id=None, current_step=None,
                                             committed_steps=[], requested_steps=None, scope="unknown")
    blockers = []
    actions = []
    evidence = []
    phase = data["status"]
    registration = (operation and operation.kind == "register" and pending and run and manifest.runtime
                    and (not pending.writes_started or (pending.prepared_at and not pending.writes
                                                       and pending.step_name == run.training_step))
                    and operation.source.manifest.last_run_id == run.run_id)
    if operation:
        data["pending_operation_id"] = operation.operation_id
    if pending and pending.delivery_operation:
        data["delivery_operation"] = pending.delivery_operation
    if run and run.delivery_operations:
        data["delivery_operations"] = run.delivery_operations
    if operation and not registration:
        blockers.append(f"pending_{operation.kind}")
    if manifest.reader_tokens:
        blockers.append("active_readers")
    if run and run.status not in TERMINAL:
        if run.terminal_status:
            phase = "finalizing"
        elif pending:
            phase = "executing"
        elif not run.current_step:
            phase = "acquired"
        elif run.current_step in run.committed_steps:
            phase = "handoff_pending"
        else:
            phase = "reserved"
        plan = manifest.runtime
        if not plan:
            blockers.append("legacy_executor_unknown")
        elif plan.recovery_executor and not stopped(plan.recovery_executor):
            blockers.append("recovery_executor_active_or_unknown")
        elif isinstance(plan.executor, CloudExecutor):
            from aigear.management.runtime_cloud import verified_stop
            evidence.extend([plan.executor.phase, plan.executor.vm_name])
            if not config or not verified_stop(plan.executor, config):
                blockers.append("cloud_stop_unverified")
            elif pending and (pending.writes or run.current_step == "model_service"):
                blockers.append("unresolved_external_write")
            else:
                evidence.append("cloud_instance_stopped")
        elif not stopped(plan.executor):
            blockers.append("executor_active_or_unknown")
        else:
            evidence.append("local_process_stopped")
        if not blockers:
            actions.append("recover")
            replay_safe = (isinstance(plan.executor, ProcessIdentity) and run.current_step in plan.replayable_steps
                           and run.current_step != "model_service" and not (pending and pending.prepared_at))
            if not registration and not (pending and pending.delivery_operation) and not run.terminal_status and (not pending or replay_safe) and run.committed_steps != plan.requested_steps:
                if isinstance(plan.executor, ProcessIdentity) or (plan.queue and run.current_step in run.committed_steps):
                    actions.append("resume")
    version = manifest.pipeline_version
    command = None
    if actions:
        command = f"aigear-task {actions[-1]} --version {version} --run-id {run.run_id} --dry-run"
    return dict(data, phase=phase, source="workspace", blockers=blockers, evidence=evidence,
                allowed_actions=actions, next_command=command, reader_count=len(manifest.reader_tokens),
                pending_writes=len(pending.writes) if pending else 0,
                updated_at=manifest.updated_at.isoformat() if generation != "0" else None)


class PipelineRuntime:
    def __init__(self, version, config=None):
        self.version = identifier(version)
        self.config = config or AigearConfig.get_config()
        self.prefix = f"runtime/{self.version}/runs"

    def _bucket(self, readonly=True):
        return closing(training_bucket(self.config, self.version, readonly=readonly))

    def status(self, run_id=None):
        with self._bucket() as bucket:
            manifest, generation = RunOwnership(bucket, self.version).read()
            if run_id and (not manifest.execution or manifest.execution.run_id != run_id):
                record = read_summary(bucket, f"{self.prefix}/{identifier(run_id)}/summary.json")
                return dict(record, source="history", allowed_actions=[])
            dispatch_receipt(bucket, manifest)
            data = diagnose(manifest, generation, self.config)
            if manifest.runtime and data["status"] in TERMINAL and not data["blockers"]:
                try:
                    read_summary(bucket, f"{self.prefix}/{data['run_id']}/summary.json")
                except ObjectNotFound:
                    data.update(phase="archive_pending", allowed_actions=["recover"],
                                next_command=f"aigear-task recover --version {self.version} "
                                             f"--run-id {data['run_id']} --dry-run")
            return data

    def history(self, limit=20, *, before=None):
        if not 1 <= limit <= 1000:
            raise ValueError("Limit must be between 1 and 1000")
        with self._bucket() as bucket:
            manifest, _ = RunOwnership(bucket, self.version).read()
            records = {}
            for item in bucket.list_metadata(self.prefix):
                if item.name.startswith(self.prefix + "/") and item.name.endswith("/summary.json"):
                    record = read_summary(bucket, item.name)
                    records[record["run_id"]] = dict(record, source="history")
            if manifest.execution:
                records[manifest.execution.run_id] = dict(summary(manifest), source="workspace")
            rows = sorted(records.values(), key=lambda row: datetime.fromisoformat(row["started_at"]),
                          reverse=True)
            if before:
                cursor = identifier(before)
                position = next((i for i, row in enumerate(rows) if row["run_id"] == cursor), None)
                if position is None:
                    raise ObjectNotFound("Unknown history cursor", phase="history")
                rows = rows[position + 1:]
            return rows[:limit]

    def inspect(self, *, apply=False):
        """One scheduled check. Only deterministic finalization, archive and cloud handoff."""
        state = self.status()
        if not apply or "recover" not in state["allowed_actions"]:
            return state
        run_id = state["run_id"]
        if state["status"] in TERMINAL:
            preview = self.recover(run_id)
            return self.recover(run_id, plan_id=preview["plan_id"])
        if state["phase"] == "finalizing" or state["committed_steps"] == state["requested_steps"]:
            action = self.recover
        elif ("resume" in state["allowed_actions"] and "cloud_instance_stopped" in state["evidence"]
              and state["phase"] == "handoff_pending"):
            action = self.resume
        else:
            return state
        preview = action(run_id)
        if preview.get("result_if_applied") == "archive":
            return self.recover(run_id, plan_id=preview["plan_id"])
        if preview["auto_attempts"] >= 3 or preview["auto_expired"]:
            return dict(state, blockers=["automatic_recovery_budget_exhausted"])
        if not preview["auto_ready"]:
            return dict(state, blockers=["automatic_recovery_backoff"])
        return self._operate(preview["action"], run_id, preview["plan_id"], automatic=True)

    def recover(self, run_id, *, plan_id=None):
        return self._operate("recover", run_id, plan_id)

    def resume(self, run_id, *, fingerprint=None, execute=None, plan_id=None):
        return self._operate("resume", run_id, plan_id, fingerprint, execute)

    def _operate(self, action, run_id, plan_id, fingerprint=None, execute=None, *, automatic=False):
        with self._bucket(readonly=plan_id is None) as bucket:
            owner = RunOwnership(bucket, self.version)
            manifest, generation = owner.read()
            run = manifest.execution
            if not run or run.run_id != identifier(run_id):
                raise ExecutionConflict("Run changed", phase="recovery")
            dispatch_receipt(bucket, manifest)
            data = diagnose(manifest, generation, self.config)
            plan = manifest.runtime
            if run.status in TERMINAL and plan:
                archive_id = digest([self.version, run_id, generation, "archive"])
                if plan_id and plan.operation_id == plan_id and action == plan.action:
                    archive(bucket, manifest)
                    return data
                if action != "recover" or data["blockers"]:
                    raise OperationIncomplete("Terminal run cannot resume", phase="recovery")
                if plan_id is None:
                    return dict(data, action="recover", result_if_applied="archive", plan_id=archive_id)
                if plan_id != archive_id:
                    raise ExecutionConflict("Expired archive plan", phase="archive")
                archive(bucket, manifest)
                return data
            if action not in data["allowed_actions"]:
                raise OperationIncomplete("Recovery requires verified stop", phase="recovery")
            cloud = isinstance(plan.executor, CloudExecutor)
            if cloud == isinstance(bucket, LocalGCSMock):
                raise OperationIncomplete("Executor backend mismatch", phase="recovery")
            if action == "resume" and not cloud and (plan.digest != fingerprint or not callable(execute)):
                raise ExecutionConflict("Execution plan changed", phase="resume")
            complete = run.committed_steps == plan.requested_steps
            outcome = run.terminal_status or ("succeeded" if complete else "failed")
            if manifest.pending_step:
                reconcile_writes(bucket, manifest)
                for output in manifest.pending_step.outputs:
                    try:
                        meta = bucket.get_metadata(f"{workspace_prefix(self.version)}/{output.path}")
                    except ObjectNotFound:
                        continue
                    if meta.generation != output.generation:
                        raise ExecutionConflict("Interrupted output changed", phase="recovery")
            if outcome == "succeeded" or action == "resume":
                for step in run.output_steps:
                    if step in run.committed_steps and step in manifest.steps:
                        record = valid_step(manifest, step, bucket, workspace_prefix(self.version))
                        if record.producer_run_id != run_id:
                            raise ExecutionConflict("Stale step", phase="recovery")
                    else:
                        raise ExecutionConflict("Missing production record", phase="recovery")
            pending = manifest.pending_step.model_dump(mode="json") if manifest.pending_step else None
            token = digest(["runtime-v2", self.config.gcp.bucket.train_bucket.bucket_name, self.version,
                            run_id, generation, action, plan.model_dump(mode="json"), run.step_attempt_token,
                            pending, data["evidence"]])
            now = datetime.now(timezone.utc)
            if plan_id is None:
                elapsed = (now - plan.auto_started_at).total_seconds() if plan.auto_started_at else 0
                since_update = (now - manifest.updated_at).total_seconds()
                return dict(data, plan_id=token, action=action, auto_attempts=plan.auto_attempts,
                            auto_expired=elapsed > 3600,
                            auto_ready=since_update >= 60 * 2 ** min(plan.auto_attempts, 3),
                            result_if_applied=outcome if action == "recover" else "continue")
            if token != plan_id:
                raise ExecutionConflict("Expired recovery plan", phase="recovery")
            if automatic:
                plan.auto_started_at = plan.auto_started_at or now
                plan.auto_attempts += 1
            if cloud:
                plan.recovery_executor = process_identity()
            else:
                plan.executor = process_identity()
            plan.operation_id, plan.action = token, action
            run.owner_token = uuid4().hex
            run.worker_token = None
            if action == "recover":
                run.terminal_status = outcome
            if manifest.pending_operation:
                manifest.pending_operation.progress_revision += 1
            owner._write(manifest, generation, "recover-acquire")
            if manifest.pending_operation:
                from .assets import Assets
                Assets._from_bucket(self.version, bucket)._resume_register(manifest.pending_operation)
                manifest, generation = owner.read()
                run = owner._owned(manifest, run_id, run.owner_token, run.current_step, run.step_attempt_token)
            audit = f"{self.prefix}/{run_id}/operations/{token}.json"
            create_once(bucket, audit, dict(action=action, evidence=data["evidence"], generation=generation,
                                            automatic=automatic, timestamp=now.isoformat(),
                                            operator=digest([socket.gethostname(), os.getpid()])))
            if manifest.pending_step:
                self._cleanup(owner, run, retry=action == "resume")
            if action == "resume" and cloud:
                from aigear.management.runtime_cloud import publish_successor
                publish_successor(self.config, manifest)
                return dict(data, phase="handoff_submitted", allowed_actions=[], next_command=None)
            if action == "resume":
                from aigear.common.asset_runtime import execute_remaining
                execute_remaining(owner, run, plan.requested_steps, execute)
            else:
                owner.finalize(run_id, run.owner_token, run.current_step, run.step_attempt_token,
                               succeeded=outcome == "succeeded", seal=lambda m: seal_run(bucket, m))
            return diagnose(*owner.read())

    @staticmethod
    def _cleanup(owner, run, *, retry):
        manifest, generation = owner.read()
        owner._owned(manifest, run.run_id, run.owner_token)
        reconcile_writes(owner.bucket, manifest)
        owner._write(manifest, generation, "recovery-cleanup")
        manifest, generation = owner.read()
        owner._owned(manifest, run.run_id, run.owner_token)
        from .lineage import queue_cleanup, drain
        from .manifest import SnapshotInput
        if retry:
            manifest.execution.retry_defaults = {edge.version: edge.asset_id for edge in manifest.pending_step.inputs
                                                 if isinstance(edge, SnapshotInput) and edge.default_selection}
        queue_cleanup(manifest, failed=True)
        cleanup_failed_step(owner.bucket, manifest)
        manifest.pending_step = None
        manifest.execution.status = "waiting"
        if retry:
            manifest.execution.current_step = None
            manifest.execution.step_attempt_token = None
        owner._write(manifest, generation, "recovery-cleaned")
        if manifest.execution.reference_cleanup:
            drain(owner)
