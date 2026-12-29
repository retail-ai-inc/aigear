"""Run diagnostics and generation-bound recovery for managed workflows."""
import hashlib
import json
import os
import re
import socket
import time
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
from aigear.management.asset_errors import AssetError, ExecutionConflict, OperationIncomplete
from aigear.management.asset_paths import identifier, workspace_prefix
from aigear.management.managed_io import cleanup_failed_step, reconcile_writes
from aigear.management.manifest import CloudExecutor, RecoveryAudit, ProcessIdentity, RuntimePlan, RunSummary, WorkspaceManifest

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


def business_digest(task):
    message = {k: v for k, v in task.items() if k not in {"run_id", "run_started_at_utc", "idempotency_key",
                                                          "owner_token", "worker_token", "step_attempt_token"}}
    raw = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def pinned(plan):
    """A request digest alone cannot authorize replay."""
    def fixed(value):
        return bool(value and value.strip() and value.strip().lower() not in {"latest", "head", "main", "master"})

    if isinstance(plan.executor, CloudExecutor):
        return bool(plan.queue and len(plan.step_digests) == len(plan.requested_steps)
                    and [item.get("step_name") for item in plan.queue] == plan.requested_steps
                    and all(item.get("scope") == plan.scope and all(
                        item.get(key) == plan.queue[0].get(key)
                        for key in ("pipeline_version", "train_bucket", "training_step", "expected_steps", "input_version")
                    ) for item in plan.queue)
                    and [business_digest(item) for item in plan.queue] == plan.step_digests
                    and all(isinstance(item.get("input_version"), str) and fixed(item["input_version"])
                            and isinstance(item.get("docker_image"), str)
                            and re.fullmatch(r".+@sha256:[0-9a-f]{64}", item.get("docker_image") or "")
                            for item in plan.queue))
    evidence = plan.versions
    return bool(evidence and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", evidence.code_revision or "") and fixed(evidence.input_version)
                and re.fullmatch("[0-9a-f]{64}", evidence.config_digest or ""))


def summary(manifest):
    run = manifest.execution
    plan = manifest.runtime
    return dict(run_id=run.run_id, status=run.status, started_at=run.run_started_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                scope=plan.scope,
                requested_steps=plan.requested_steps,
                committed_steps=run.committed_steps, current_step=run.current_step,
                attempt_no=plan.attempt_no,
                **({"delivery_operations": run.delivery_operations} if run.delivery_operations else {}))


def read_summary(bucket, path):
    record = bucket.read_json(path)
    try:
        result = RunSummary.model_validate(record)
    except ValueError as exc:
        raise ExecutionConflict("Invalid history record", phase="history") from exc
    if result.run_id != path.split("/")[-2]:
        raise ExecutionConflict("Invalid history identity", phase="history")
    return result.canonical()


def read_run_result(bucket, version, run_id):
    """Read exact evidence without probing executors or enumerating history."""
    key = f"runtime/{identifier(version)}/runs/{identifier(run_id)}/summary.json"
    try:
        data = read_summary(bucket, key)
        source = "summary"
    except ObjectNotFound:
        manifest = WorkspaceManifest.from_json(json.dumps(bucket.read_json(f"{workspace_prefix(version)}/manifest.json")))
        if (manifest.schema_version != 2 or manifest.pipeline_version != version
                or not manifest.execution or manifest.execution.run_id != run_id):
            return None
        data = summary(manifest)
        source = "workspace"
    return dict(source=source, pipeline_version=version, **{
        field: data[field] for field in ("run_id", "status", "requested_steps", "committed_steps")
    })


def create_once(bucket, key, data):
    try:
        bucket.write_json(key, data, if_generation_match="0")
    except PreconditionFailed:
        if bucket.read_json(key) != data:
            raise ExecutionConflict("Conflicting runtime record", phase="archive")


def archive(bucket, manifest):
    from aigear.common.lifecycle_log import run_event
    status = manifest.execution.status
    if status not in TERMINAL:
        raise ExecutionConflict("Active run cannot be archived", phase="archive")
    try:
        _archive(bucket, manifest)
    except Exception:
        run_event(manifest, "managed_run_" + status, archive_status="archive_pending")
        raise
    run_event(manifest, "managed_run_" + status, archive_status="archived")


def _archive(bucket, manifest):
    run = manifest.execution
    if run.status not in TERMINAL:
        raise ExecutionConflict("Active run cannot be archived", phase="archive")
    key = f"runtime/{manifest.pipeline_version}/runs/{run.run_id}/summary.json"
    record = summary(manifest)
    try:
        existing = read_summary(bucket, key)
    except ObjectNotFound:
        try:
            bucket.write_json(key, record, if_generation_match="0")
            return
        except (PreconditionFailed, OSError):
            existing = read_summary(bucket, key)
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


def acquire_local(owner, requested, expected, scope, fingerprint, key=None, replayable_steps=(), training_step="training", versions=None):
    run_id = uuid4().hex
    # Windows wall time may have a coarser tick than a short local task.
    # Wait only for a new identity. Never advance a stored request past the watermark.
    watermark = owner.read()[0].latest_run_started_at
    started = datetime.now(timezone.utc)
    if started == watermark:
        time.sleep(0.02)
        started = datetime.now(timezone.utc)
    if len(requested) != len(set(requested)):
        raise ValueError("Duplicate requested steps")
    if key is not None and (not key or not fingerprint or not versions):
        raise ValueError("Request key and immutable plan are required")
    if not requested or scope not in {"full", "single"} or (scope == "single" and len(requested) != 1):
        raise ValueError("Invalid workflow scope")
    if versions is not None:
        from aigear.management.manifest import VersionEvidence
        versions = VersionEvidence.model_validate(versions).model_dump()
    fingerprint = fingerprint or digest([owner.pipeline_version, scope, requested, expected, training_step, versions])
    plan = RuntimePlan(scope=scope, requested_steps=requested, digest=fingerprint,
                       executor=process_identity(), versions=versions, replayable_steps=list(replayable_steps))
    if key and not pinned(plan):
        raise ValueError("Request key requires fixed code and input versions")
    request_digest = digest([fingerprint, scope, requested, expected, training_step,
                             plan.versions.model_dump() if plan.versions else None])
    if key:
        plan.request_ref = digest(key)
        prefix = f"runtime/{owner.pipeline_version}"
        path = f"{prefix}/requests/{plan.request_ref}.json"
        record = dict(run_id=run_id, started_at=started.isoformat(), digest=request_digest,
                      training_step=training_step, requested_steps=list(requested))
        try:
            owner.bucket.write_json(path, record, if_generation_match="0")
        except PreconditionFailed:
            record = owner.bucket.read_json(path)
            if (record["digest"] != request_digest or record.get("training_step", "training") != training_step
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


def sources_match(manifest, resolver):
    plan = manifest.runtime
    versions = plan.versions
    sources = versions.sources if versions else {}
    for step, names in (versions.required_inputs if versions else {}).items():
        if not set(names).issubset(sources):
            return False
        if step in manifest.execution.committed_steps:
            record = manifest.steps.get(step)
            if not record or record.producer_run_id != manifest.execution.run_id or not set(names).issubset(
                    item.name for item in record.inputs if item.kind == "external"):
                return False
    records = [manifest.steps[name] for name in manifest.execution.committed_steps if name in manifest.steps]
    if manifest.pending_step:
        records.append(manifest.pending_step)
    inputs = manifest.execution.retry_inputs + [item for record in records for item in record.inputs]
    for item in inputs:
        if item.kind == "external" and (not item.version or sources.get(item.name) != item.version):
            return False
    if not sources:
        return True
    if not callable(resolver):
        return False
    try:
        return resolver(versions.input_version) == sources
    except Exception:
        return False


def diagnose(manifest, generation, config=None, resolver=None):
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
    if pending and pending.deployment:
        data["deployment_targets"] = [t.resource for t in pending.deployment.targets]
        blockers.append("unresolved_external_write")
    if pending and pending.delivery_operation:
        data["delivery_operation"] = pending.delivery_operation
    if run and run.delivery_operations:
        data["delivery_operations"] = run.delivery_operations
    if operation and not registration:
        blockers.append(f"pending_{operation.kind}")
    if manifest.reader_tokens:
        blockers.append("active_readers")
    if manifest.runtime:
        data["executor_type"] = "cloud" if isinstance(manifest.runtime.executor, CloudExecutor) else "local"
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
        if plan.recovery_executor and not stopped(plan.recovery_executor):
            blockers.append("recovery_executor_active_or_unknown")
        elif isinstance(plan.executor, CloudExecutor):
            from aigear.management.runtime_cloud import verified_stop
            evidence.extend([plan.executor.phase, plan.executor.vm_name])
            if not config or not verified_stop(plan.executor, config):
                blockers.append("cloud_stop_unverified")
            elif pending and pending.writes:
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
            if pinned(plan) and sources_match(manifest, resolver) and not registration and not (pending and pending.delivery_operation) and not run.terminal_status and (not pending or replay_safe) and run.committed_steps != plan.requested_steps:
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


def _verify_resume_inputs(bucket, manifest, config):
    run, plan = manifest.execution, manifest.runtime
    if isinstance(plan.executor, CloudExecutor):
        if any(item.get("pipeline_version") != manifest.pipeline_version
               or item.get("train_bucket") != config.gcp.bucket.train_bucket.bucket_name
               or item.get("expected_steps") != run.expected_steps
               or item.get("training_step", "training") != run.training_step
               for item in plan.queue):
            raise ExecutionConflict("Cloud request no longer matches workspace", phase="resume")
    from .lineage import validate_edge
    from .manifest import ManagedInput, SnapshotInput
    inputs = run.retry_inputs + (manifest.pending_step.inputs if manifest.pending_step else [])
    for source in inputs:
        if isinstance(source, SnapshotInput):
            validate_edge(bucket, source)
        elif isinstance(source, ManagedInput):
            producer = valid_step(manifest, source.step_name, bucket, workspace_prefix(manifest.pipeline_version))
            output = next((o for o in producer.outputs if o.path == source.artifact), None)
            if not output or (producer.producer_run_id, producer.producer_step_revision, output.generation,
                              output.size, output.crc32c) != (source.run_id, source.step_revision,
                              source.observed_object.generation, source.size, source.crc32c):
                raise ExecutionConflict("Running input changed", phase="resume")


def _verify_outputs(bucket, manifest):
    run = manifest.execution
    run_id = run.run_id
    if manifest.pending_step:
        preview = manifest.model_copy(deep=True)
        reconcile_writes(bucket, preview, preview=True)
        for output in preview.pending_step.outputs:
            try:
                meta = bucket.get_metadata(f"{workspace_prefix(manifest.pipeline_version)}/{output.path}")
            except ObjectNotFound:
                continue
            if meta.generation != output.generation:
                raise ExecutionConflict("Interrupted output changed", phase="recovery")
    for step in run.output_steps:
        if step in run.committed_steps and step in manifest.steps:
            record = valid_step(manifest, step, bucket, workspace_prefix(manifest.pipeline_version))
            if record.producer_run_id != run_id:
                raise ExecutionConflict("Stale step", phase="recovery")
        else:
            raise ExecutionConflict("Missing production record", phase="recovery")


class PipelineRuntime:
    def __init__(self, version, config=None, *, input_resolver=None):
        self.input_resolver = input_resolver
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
            data = diagnose(manifest, generation, self.config, self.input_resolver)
            if data["allowed_actions"]:
                try:
                    _verify_outputs(bucket, manifest)
                except (AssetError, OSError):
                    data.update(blockers=["unverified_output"], allowed_actions=[], next_command=None)
                if "resume" in data["allowed_actions"]:
                    try:
                        _verify_resume_inputs(bucket, manifest, self.config)
                    except (AssetError, OSError):
                        data.update(allowed_actions=["recover"], resume_blockers=["unverified_input"],
                                    next_command=f"aigear-task recover --version {self.version} "
                                                 f"--run-id {data['run_id']} --dry-run")
            if manifest.runtime and data["status"] in TERMINAL and not data["blockers"]:
                try:
                    record = read_summary(bucket, f"{self.prefix}/{data['run_id']}/summary.json")
                    if record != summary(manifest):
                        raise ExecutionConflict("Conflicting runtime summary", phase="history")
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
                current = summary(manifest)
                archived = records.get(manifest.execution.run_id)
                if archived and archived != dict(current, source="history"):
                    raise ExecutionConflict("Conflicting runtime summary", phase="history")
                records[manifest.execution.run_id] = dict(current, source="workspace")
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

    def recover(self, run_id, *, plan_id=None, verify_deployment=False):
        return self._operate("recover", run_id, plan_id, verify_deployment=verify_deployment)

    def resume(self, run_id, *, fingerprint=None, execute=None, plan_id=None):
        return self._operate("resume", run_id, plan_id, fingerprint, execute)

    def _operate(self, action, run_id, plan_id, fingerprint=None, execute=None, *, automatic=False, verify_deployment=False):
        from aigear.common.asset_runtime import managed_worker
        if managed_worker():
            raise ExecutionConflict("Worker cannot take over an execution", phase="recovery")
        with self._bucket(readonly=plan_id is None) as bucket:
            owner = RunOwnership(bucket, self.version)
            manifest, generation = owner.read()
            run = manifest.execution
            if not run or run.run_id != identifier(run_id):
                raise ExecutionConflict("Run changed", phase="recovery")
            dispatch_receipt(bucket, manifest)
            data = diagnose(manifest, generation, self.config, self.input_resolver)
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
            matched = None
            if verify_deployment and data["blockers"] == ["unresolved_external_write"]:
                from .runtime_cloud import deployment_evidence
                intent = manifest.pending_step.deployment
                expected_attempt = hashlib.sha256(run.step_attempt_token.encode()).hexdigest()[:12]
                if (not intent or run.current_step != "model_service" or run.terminal_status
                        or "cloud_instance_stopped" not in data["evidence"]
                        or intent.run_id != run_id or intent.attempt_id != expected_attempt):
                    raise OperationIncomplete("Cannot verify deployment identity", phase="deployment")
                try:
                    matched = deployment_evidence(intent, self.config, self.version)
                except Exception as exc:
                    if plan_id:
                        raise OperationIncomplete("Deployment remains unresolved", phase="deployment") from exc
                    return dict(data, reason=type(exc).__name__,
                                next_command=f"aigear-task recover --version {self.version} --run-id {run_id} "
                                             "--verify-deployment --dry-run")
                if not matched or len(matched) != len(intent.targets):
                    raise OperationIncomplete("Partial deployment evidence", phase="deployment")
                data.update(checked_resources=matched, blockers=[], allowed_actions=["recover"])
                data["evidence"].append("deployment_verified")
            if action not in data["allowed_actions"]:
                raise OperationIncomplete("Recovery requires verified stop", phase="recovery")
            cloud = isinstance(plan.executor, CloudExecutor)
            if cloud and isinstance(bucket, LocalGCSMock):
                raise OperationIncomplete("Executor backend mismatch", phase="recovery")
            if action == "resume" and not cloud and (plan.digest != fingerprint or not callable(execute)):
                raise ExecutionConflict("Execution plan changed", phase="resume")
            if action == "resume":
                _verify_resume_inputs(bucket, manifest, self.config)
            complete = run.committed_steps + ([run.current_step] if matched else []) == plan.requested_steps
            if matched and not complete and (not pinned(plan) or not sources_match(manifest, self.input_resolver)):
                raise OperationIncomplete("Non-final deployment requires a verified handoff", phase="deployment")
            outcome = run.terminal_status or ("succeeded" if complete else "failed")
            _verify_outputs(bucket, manifest)
            pending = manifest.pending_step.model_dump(mode="json") if manifest.pending_step else None
            token = digest(["runtime-v2", self.config.gcp.bucket.train_bucket.bucket_name, self.version,
                            run_id, generation, action, plan.model_dump(mode="json"), run.step_attempt_token,
                            pending, data["evidence"], matched])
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
            def ensure_audit(audit):
                key = f"{self.prefix}/{run_id}/operations/{audit.operation_id}.json"
                create_once(bucket, key, audit.model_dump(mode="json"))

            if plan.recovery_audit:
                ensure_audit(plan.recovery_audit)
            retry_handoff = cloud and action == plan.action == "resume" and plan.recovery_executor
            plan.recovery_executor = process_identity()
            plan.recovery_audit = RecoveryAudit(
                operation_id=token, previous_operation=plan.operation_id, previous_owner_digest=digest(run.owner_token),
                attempt_id=hashlib.sha256(run.step_attempt_token.encode()).hexdigest()[:12] if run.step_attempt_token else None,
                plan_id=token, taken_at=now, details=dict(action=action, evidence=data["evidence"], generation=generation,
                    automatic=automatic, resources=matched, operator=digest([socket.gethostname(), os.getpid()])))
            plan.operation_id, plan.action = token, action
            if not retry_handoff:
                run.owner_token = uuid4().hex
            run.worker_token = None
            if action == "recover" and not matched:
                run.terminal_status = outcome
            if manifest.pending_operation:
                manifest.pending_operation.progress_revision += 1
            owner._write(manifest, generation, "recover-acquire")
            ensure_audit(plan.recovery_audit)
            manifest, generation = owner.read()
            run = owner._owned(manifest, run_id, run.owner_token, run.current_step, run.step_attempt_token)
            if manifest.runtime.operation_id != token:
                raise ExecutionConflict("Recovery operation changed", phase="recovery")
            if matched:
                if deployment_evidence(manifest.pending_step.deployment, self.config, self.version) != matched:
                    raise ExecutionConflict("Deployment evidence changed", phase="deployment")
                run.committed_steps.append(run.current_step)
                run.status, run.terminal_status = ("finalizing", "succeeded") if complete else ("waiting", None)
                manifest.pending_step = None
                owner._write(manifest, generation, "deployment-confirmed")
                if not complete:
                    return dict(data, phase="handoff_pending", allowed_actions=[], next_command=None)
            if manifest.pending_operation:
                from .assets import Assets
                Assets._from_bucket(self.version, bucket)._resume_register(manifest.pending_operation)
                manifest, generation = owner.read()
                run = owner._owned(manifest, run_id, run.owner_token, run.current_step, run.step_attempt_token)
            if manifest.pending_step:
                self._cleanup(owner, run, retry=action == "resume")
            if action == "resume" and cloud:
                from aigear.management.runtime_cloud import publish_successor
                try:
                    publish_successor(self.config, manifest)
                except Exception:
                    current, _ = owner.read()
                    successor = owner._owned(current, run_id, run.owner_token)
                    if successor.step_attempt_token == run.step_attempt_token:
                        raise
                return dict(data, phase="handoff_submitted", allowed_actions=[], next_command=None)
            if action == "resume":
                from aigear.common.asset_runtime import execute_remaining
                def checked_execute(step):
                    current, _ = owner.read()
                    if not sources_match(current, self.input_resolver):
                        raise ExecutionConflict("Input source changed", phase="resume")
                    execute(step)

                execute_remaining(owner, run, plan.requested_steps, checked_execute, self.config)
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
            manifest.execution.retry_defaults.update({
                edge.version: edge.asset_id for edge in manifest.pending_step.inputs
                if isinstance(edge, SnapshotInput) and edge.default_selection
            })
            for edge in manifest.pending_step.inputs:
                if edge not in manifest.execution.retry_inputs:
                    manifest.execution.retry_inputs.append(edge)
            manifest.execution.retry_references = manifest.pending_step.reference_intents
            manifest.pending_step.reference_intents = []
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
