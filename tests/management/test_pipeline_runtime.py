from types import SimpleNamespace

import pytest

from aigear.common.asset_context import RunOwnership
from aigear.common.asset_runtime import run_local_pipeline, training_bucket
from aigear.management.asset_errors import ExecutionConflict, OperationIncomplete
from aigear.management.pipeline_runtime import PipelineRuntime, acquire_local


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = SimpleNamespace(on=False, train_bucket=SimpleNamespace(bucket_name="train"))
    return PipelineRuntime("v1", SimpleNamespace(gcp=SimpleNamespace(gcp_project_id="project", bucket=settings)))


VERSIONS = dict(code_revision="a" * 40, input_version="snapshot-42", config_digest="b" * 64)


def start(runtime):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a", "b"], ["a", "b"], "full", "revision", versions=VERSIONS)
    return owner, run


def test_empty_status_is_readonly(runtime, tmp_path):
    assert runtime.status()["status"] == "idle"
    assert runtime.history() == []
    assert not list(tmp_path.iterdir())


def test_duplicate_and_history(runtime):
    calls = []

    def invoke(key, revision="fixed"):
        return run_local_pipeline("v1", runtime.config, ["a"], calls.append, fingerprint=revision, key=key, versions=VERSIONS)

    assert invoke("daily") == "succeeded"
    first = runtime.status()["run_id"]
    assert invoke("next") == "succeeded"
    assert invoke("daily") == "succeeded"
    assert calls == ["a", "a"]
    assert len(runtime.history()) == 2
    assert runtime.status(first)["source"] == "history"
    with pytest.raises(ExecutionConflict):
        invoke("daily", "changed")


def test_preview_stale_and_duplicate(runtime, monkeypatch):
    owner, run = start(runtime)
    with pytest.raises(OperationIncomplete):
        runtime.recover(run.run_id)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    preview = runtime.recover(run.run_id)
    assert preview["phase"] == "acquired"
    owner.prepare_step(run.run_id, run.owner_token, "a")
    with pytest.raises(ExecutionConflict):
        runtime.recover(run.run_id, plan_id=preview["plan_id"])
    plan = runtime.recover(run.run_id)["plan_id"]
    for _ in range(2):
        assert runtime.recover(run.run_id, plan_id=plan)["status"] == "failed"


def test_resume_skips_committed_prefix(runtime, monkeypatch):
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    with owner.claim(run.run_id, run.owner_token, "a", attempt.step_attempt_token) as context:
        context.commit()
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    calls = []
    with pytest.raises(ExecutionConflict):
        runtime.resume(run.run_id, fingerprint="drift", execute=calls.append)
    preview = runtime.resume(run.run_id, fingerprint="revision", execute=calls.append)
    runtime.resume(run.run_id, fingerprint="revision", execute=calls.append, plan_id=preview["plan_id"])
    assert calls == ["b"]
    assert runtime.status()["status"] == "succeeded"


def test_running_cannot_replay(runtime, monkeypatch):
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    with owner.claim(run.run_id, run.owner_token, "a", attempt.step_attempt_token):
        pass
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    assert runtime.status()["allowed_actions"] == ["recover"]
    preview = runtime.recover(run.run_id)
    assert runtime.recover(run.run_id, plan_id=preview["plan_id"])["status"] == "failed"



def test_process_exit_and_recovery(runtime):
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src")
               + os.pathsep + os.environ.get("PYTHONPATH", ""))
    script = '''
import os
from aigear.db.bucket import LocalGCSMock
from aigear.management.asset_paths import local_asset_roots
from pathlib import Path
from aigear.common.asset_context import RunOwnership
from aigear.management.pipeline_runtime import acquire_local
owner = RunOwnership(LocalGCSMock("project", local_asset_roots(Path.cwd(), "train", "v1")), "v1")
run = acquire_local(owner, ["a"], ["a"], "full", "test")
attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
with owner.claim(run.run_id, run.owner_token, "a", attempt.step_attempt_token):
    os._exit(37)
'''
    assert subprocess.run([sys.executable, "-c", script], env=env, timeout=30).returncode == 37
    state = runtime.inspect()
    assert state["allowed_actions"] == ["recover"]
    assert runtime.inspect(apply=True)["status"] == "running"
    preview = runtime.recover(state["run_id"])
    assert runtime.recover(state["run_id"], plan_id=preview["plan_id"])["status"] == "failed"
    assert run_local_pipeline("v1", runtime.config, ["a"], lambda _: None, fingerprint="test") == "succeeded"
    assert runtime.history(1, before=runtime.status()["run_id"])[0]["status"] == "failed"


def test_cli_readonly_and_plan_argument(runtime, monkeypatch, capsys):
    import json
    import sys
    from aigear.cli.task_running import task_run
    from aigear.common.config import AigearConfig
    monkeypatch.setattr(AigearConfig, "get_config", lambda: runtime.config)
    monkeypatch.setattr(sys, "argv", ["aigear-task", "status", "--version", "v1", "--json"])
    task_run()
    assert json.loads(capsys.readouterr().out)["status"] == "idle"
    monkeypatch.setattr(sys, "argv", ["aigear-task", "recover", "--version", "v1", "--run-id", "r", "--apply"])
    with pytest.raises(SystemExit) as failure:
        task_run()
    assert failure.value.code == 2


def test_auto_finalize_after_backoff_and_repair_missing_summary(runtime, monkeypatch):
    from datetime import datetime, timedelta, timezone
    owner, run = start(runtime)
    for step in ["a", "b"]:
        attempt = owner.prepare_step(run.run_id, run.owner_token, step)
        with owner.claim(run.run_id, run.owner_token, step, attempt.step_attempt_token) as context:
            context.commit()
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    assert runtime.inspect(apply=True)["blockers"] == ["automatic_recovery_backoff"]
    manifest, generation = owner.read()
    manifest.updated_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    owner.bucket.write_json(owner.key, manifest.model_dump(mode="json"), if_generation_match=generation)
    assert runtime.inspect(apply=True)["status"] == "succeeded"
    key = f"{runtime.prefix}/{run.run_id}/summary.json"
    owner.bucket.delete(key, if_generation_match=owner.bucket.get_metadata(key).generation)
    assert runtime.inspect()["phase"] == "archive_pending"
    assert runtime.inspect(apply=True)["status"] == "succeeded"
    assert runtime.status()["allowed_actions"] == []


def test_owned_interrupted_upload_and_external_replacement(runtime, monkeypatch):
    from aigear.management.managed_io import prepare_write
    from aigear.management.asset_paths import workspace_prefix
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    with owner.claim(run.run_id, run.owner_token, "a", attempt.step_attempt_token) as context:
        intent = prepare_write(context, "feature/file")
        name = f"{workspace_prefix('v1')}/{intent.path}"
        obj = owner.bucket.write_bytes(name, b"data", if_generation_match="0",
                                       metadata={"aigear_write_id": intent.write_id})
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    preview = runtime.recover(run.run_id)
    owner.bucket.write_bytes(name, b"external", if_generation_match=obj.generation)
    with pytest.raises(ExecutionConflict):
        runtime.recover(run.run_id, plan_id=preview["plan_id"])
    assert owner.bucket.read_bytes(name) == b"external"
    assert runtime.inspect(apply=True)["allowed_actions"] == []
    assert runtime.status()["blockers"] == ["unverified_output"]
    assert owner.read()[0].pending_step.writes


def test_explicit_pure_step_replay_rotates_attempt(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a"], ["a"], "full", "fixed", replayable_steps=["a"], versions=VERSIONS)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    with owner.claim(run.run_id, run.owner_token, "a", attempt.step_attempt_token):
        pass
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    calls = []
    preview = runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append)
    result = runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append, plan_id=preview["plan_id"])
    assert result["status"] == "succeeded"
    assert result["attempt_no"] == 2
    assert calls == ["a"]
    assert owner.read()[0].execution.step_attempt_token != attempt.step_attempt_token


def test_request_race_returns_winners_state(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    acquire = owner.acquire

    def concurrent_acquire(run_id, started, **kwargs):
        acquire(run_id, started, **kwargs)
        raise ExecutionConflict("Lost reservation race", phase="acquire")

    monkeypatch.setattr(owner, "acquire", concurrent_acquire)
    assert acquire_local(owner, ["a"], ["a"], "full", "fixed", key="daily", versions=VERSIONS) == "waiting"
    assert runtime.status()["committed_steps"] == []


@pytest.mark.parametrize("versions", [None, {}, {**VERSIONS, "code_revision": "HEAD"},
                                      {**VERSIONS, "code_revision": "dev"},
                                      {**VERSIONS, "input_version": "latest"},
                                      {**VERSIONS, "config_digest": "changed"}])
def test_request_digest_does_not_grant_resume(runtime, monkeypatch, versions):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a"], ["a"], "full", "digest", versions=versions)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    assert runtime.status()["allowed_actions"] == ["recover"]
    with pytest.raises(OperationIncomplete):
        runtime.resume(run.run_id, fingerprint="digest", execute=lambda _: None)


def test_v2_shared_wire_contract(runtime):
    import json
    import subprocess
    from pathlib import Path
    from aigear.management.manifest import WorkspaceManifest, RunSummary
    from aigear.management.pipeline_runtime import summary, read_run_result

    owner, run = start(runtime)
    active = owner.read()[0].model_dump(mode="json")
    idle = dict(active, runtime=None, execution=None)
    execution = active["execution"]
    terminal = dict(active, execution=dict(execution, status="succeeded", terminal_status="succeeded",
                                          committed_steps=["a", "b"], delivery_operations={"模型": "op"}))
    record = summary(WorkspaceManifest.model_validate(terminal))
    invalid = [dict(active, execution=None), dict(active, runtime=None),
               dict(active, execution=dict(execution, requested_steps=["a"])),
               dict(active, execution=dict(execution, committed_steps=["b"])),
               dict(terminal, execution=dict(terminal["execution"], committed_steps=["a"]))]
    for item in invalid:
        with pytest.raises(ValueError):
            WorkspaceManifest.model_validate(item)
    failed = dict(active, execution=dict(execution, status="finalizing", terminal_status="failed"))
    recovered = dict(failed, runtime=dict(active["runtime"], action="recover", recovery_audit=dict(
        operation_id="abc", plan_id="abc", previous_owner_digest="hash", taken_at=execution["run_started_at"])))
    cases = [idle, active, terminal, record, failed, recovered, *invalid]
    bridge = Path(__file__).resolve().parents[1] / "infrastructure/gcp/asset_protocol_bridge.mjs"
    result = json.loads(subprocess.check_output(["node", str(bridge)],
                        input=json.dumps(dict(action="validate", cases=cases)).encode()))["result"]
    for original, returned in zip(cases[:3], result[:3]):
        assert WorkspaceManifest.model_validate(returned) == WorkspaceManifest.model_validate(original)
    assert RunSummary.model_validate(result[3]).canonical() == record
    assert all(WorkspaceManifest.model_validate(item) for item in result[4:6])
    assert result[6:] == [None] * len(invalid)
    assert read_run_result(owner.bucket, "v1", "other") is None
    assert read_run_result(owner.bucket, "v1", run.run_id)["source"] == "workspace"


def test_cloud_handoff_requires_intact_queue():
    import json
    from pathlib import Path
    from aigear.management.manifest import RuntimePlan
    from aigear.management.pipeline_runtime import pinned, business_digest
    fixture = Path(__file__).resolve().parents[1] / "infrastructure/gcp/runtime-v2.json"
    tasks = json.loads(fixture.read_text())["tasks"]
    plan = RuntimePlan(scope="full", requested_steps=[item["step_name"] for item in tasks],
                       executor=dict(project="project", vm_name="worker", zones=["a"], phase="created"),
                       digest="request", queue=tasks, step_digests=list(map(business_digest, tasks)))
    assert pinned(plan)
    plan.queue[1]["training_step"] = "changed"
    assert not pinned(plan)
    plan.queue.pop()
    assert not pinned(plan)


@pytest.mark.parametrize("scope", ["full", "single"])
def test_unpinned_execution_archives_explicit_scope(runtime, scope):
    assert run_local_pipeline("v1", runtime.config, ["a"], lambda _: None, scope=scope) == "succeeded"
    state = runtime.status()
    assert state["scope"] == scope
    assert runtime.status(state["run_id"])["committed_steps"] == ["a"]
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    assert owner.read()[0].schema_version == 2
    assert owner.bucket.read_json(f"runtime/v1/runs/{state['run_id']}/summary.json")["scope"] == scope


def test_source_drift_between_preview_and_apply(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a"], ["a"], "full", "fixed",
                        versions={**VERSIONS, "sources": {"rows": "42"}})
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    assert "resume" not in runtime.status()["allowed_actions"]
    runtime.input_resolver = lambda version: {"rows": "42"}
    calls = []
    preview = runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append)
    runtime.input_resolver = lambda version: {"rows": "43"}
    before = owner.read()
    with pytest.raises(OperationIncomplete):
        runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append, plan_id=preview["plan_id"])
    assert owner.read() == before and not calls


def test_worker_environment_precedes_local_versions(runtime, monkeypatch):
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    calls = []
    for key, value in dict(RUN_ID=run.run_id, OWNER_TOKEN=run.owner_token, PIPELINE_VERSION="v1",
                           TRAIN_BUCKET="train", STEP_NAME="a", RUNTIME_REVISION="local", INPUT_VERSION="snapshot-42").items():
        monkeypatch.setenv("AIGEAR_" + key, value)
    with pytest.raises(ExecutionConflict):
        run_local_pipeline("v1", runtime.config, ["a"], calls.append)
    monkeypatch.setenv("AIGEAR_STEP_ATTEMPT_TOKEN", attempt.step_attempt_token)
    for _ in range(2):
        run_local_pipeline("v1", runtime.config, ["a"], calls.append)
    assert calls == ["a"]
    assert runtime.status()["run_id"] == run.run_id


def test_key_busy_then_expired_without_ghost_history(runtime):
    owner, active = start(runtime)

    def submit():
        return acquire_local(owner, ["a"], ["a"], "full", "fixed", key="busy", versions=VERSIONS)

    with pytest.raises(ExecutionConflict, match="occupied"):
        submit()
    owner.finalize(active.run_id, active.owner_token, None, None, succeeded=False, seal=lambda _: None)
    assert run_local_pipeline("v1", runtime.config, ["a"], lambda _: None) == "succeeded"
    with pytest.raises(ExecutionConflict, match="watermark"):
        submit()
    assert len(runtime.history()) == 2


def test_interrupted_request_reuses_allocated_identity(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    captured = []
    def submit():
        return acquire_local(owner, ["a"], ["a"], "full", "fixed", key="same", versions=VERSIONS)
    def crash(run_id, started, **kwargs):
        captured.append((run_id, started))
        raise OSError("before workspace")
    with monkeypatch.context() as patch:
        patch.setattr(owner, "acquire", crash)
        with pytest.raises(OSError):
            submit()
    assert runtime.history() == []
    run = submit()
    assert captured == [(run.run_id, run.run_started_at)]
    assert submit() == "waiting"
    with pytest.raises(ExecutionConflict):
        acquire_local(owner, ["a"], ["a"], "single", "fixed", key="same", versions=VERSIONS)


def test_fixed_worker_cannot_switch_input_or_start_local_run(runtime, monkeypatch):
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    for key, value in dict(RUN_ID=run.run_id, OWNER_TOKEN=run.owner_token, PIPELINE_VERSION="v1",
                           TRAIN_BUCKET="train", STEP_NAME="a", INPUT_VERSION="wrong",
                           STEP_ATTEMPT_TOKEN=attempt.step_attempt_token).items():
        monkeypatch.setenv("AIGEAR_" + key, value)
    before = owner.read()
    with pytest.raises(ExecutionConflict, match="input version"):
        run_local_pipeline("v1", runtime.config, ["a"], pytest.fail)
    with pytest.raises(ExecutionConflict):
        runtime.recover(run.run_id)
    assert owner.read() == before


@pytest.mark.parametrize("state,expected", [("RUNNING", False), ("TERMINATED", True), ("denied", False)])
def test_dispatch_receipt_stop_proof(runtime, monkeypatch, state, expected):
    from unittest.mock import MagicMock
    import hashlib
    from aigear.management import runtime_cloud
    from aigear.management.manifest import CloudExecutor
    from aigear.management.pipeline_runtime import dispatch_receipt
    owner, run = start(runtime)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "a")
    manifest, _ = owner.read()
    executor = CloudExecutor(project="project", zones=["zone-a"], vm_name="job", phase="submitted")
    manifest.runtime.executor = executor
    ref = hashlib.sha256(attempt.step_attempt_token.encode()).hexdigest()
    receipt = dict(project="project", zones=["zone-a"], vm_name="job", phase="created",
                   zone="zone-a", operation="insert-1", instance_id="123")
    owner.bucket.write_json(f"{runtime.prefix}/{run.run_id}/dispatch/{ref}.json", receipt)
    dispatch_receipt(owner.bucket, manifest)
    client = MagicMock()
    monkeypatch.setattr(runtime_cloud, "session", lambda: client)
    response = client.__enter__.return_value.get.return_value
    response.status_code = 200
    if state == "denied":
        response.raise_for_status.side_effect = PermissionError()
    response.json.side_effect = [dict(id="123", status=state), dict(status="DONE", operationType="insert",
        targetId="123", targetLink="/projects/project/zones/zone-a/instances/job")]
    assert runtime_cloud.verified_stop(manifest.runtime.executor, runtime.config) is expected


@pytest.mark.parametrize("lost", [False, True])
def test_recovery_audit_repaired_before_side_effects(runtime, monkeypatch, lost):
    owner, run = start(runtime)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    from aigear.management import pipeline_runtime as module
    original = module.create_once

    def interrupt(bucket, key, data):
        if lost:
            original(bucket, key, data)
        raise OSError("audit")
    preview = runtime.recover(run.run_id)
    with monkeypatch.context() as patch:
        patch.setattr(module, "create_once", interrupt)
        with pytest.raises(OSError):
            runtime.recover(run.run_id, plan_id=preview["plan_id"])
    first = owner.read()[0].runtime.recovery_audit
    assert first.operation_id == preview["plan_id"]
    before = owner.read()
    with monkeypatch.context() as patch:
        patch.setattr(module, "stopped", lambda identity: identity != before[0].runtime.recovery_executor)
        assert "recovery_executor_active_or_unknown" in runtime.status()["blockers"]
        with pytest.raises(OperationIncomplete):
            runtime.recover(run.run_id)
    assert owner.read() == before
    with pytest.raises(ExecutionConflict):
        runtime.recover(run.run_id, plan_id=preview["plan_id"])
    second = runtime.recover(run.run_id)
    runtime.recover(run.run_id, plan_id=second["plan_id"])
    assert owner.bucket.read_json(f"{runtime.prefix}/{run.run_id}/operations/{first.operation_id}.json") == first.model_dump(mode="json")
    assert owner.read()[0].runtime.recovery_audit.previous_operation == first.operation_id


def test_explicit_deployment_verification_fences_resource_version(runtime, monkeypatch):
    import hashlib
    from aigear.management.manifest import CloudExecutor, DeploymentIntent
    from aigear.management import runtime_cloud
    from aigear.management import pipeline_runtime as module
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["model_service"], ["model_service"], "single", None)
    attempt = owner.prepare_step(run.run_id, run.owner_token, "model_service")
    with owner.claim(run.run_id, run.owner_token, "model_service", attempt.step_attempt_token) as context:
        manifest, generation = context.current()
        manifest.runtime.executor = CloudExecutor(project="project", zones=["a"], phase="created", zone="a",
                                                  vm_name="test", operation="op", instance_id="1")
        manifest.pending_step.deployment = DeploymentIntent(
            project="project", cluster="test", location="region", run_id=run.run_id,
            attempt_id=hashlib.sha256(attempt.step_attempt_token.encode()).hexdigest()[:12],
            namespace="default", resource="deployment/test", manifest_digest="digest",
            targets=[dict(resource="deployment/test", namespace="default", config_digest="config")])
        owner._write(manifest, generation, "intent")
    monkeypatch.setattr(module, "LocalGCSMock", type(None))
    monkeypatch.setattr(runtime_cloud, "verified_stop", lambda *args: True)
    evidence = [{"uid": "1", "resource_version": "2"}]
    monkeypatch.setattr(runtime_cloud, "deployment_evidence", lambda *args: evidence)
    assert runtime.inspect(apply=True)["blockers"] == ["unresolved_external_write"]
    with pytest.raises(OperationIncomplete):
        runtime.recover(run.run_id)
    def recover(plan_id=None):
        return runtime.recover(run.run_id, verify_deployment=True, plan_id=plan_id)
    preview = recover()
    before = owner.read()
    evidence[0]["resource_version"] = "3"
    with pytest.raises(ExecutionConflict):
        recover(preview["plan_id"])
    assert owner.read() == before
    token = recover()["plan_id"]
    for _ in range(2):
        assert recover(token)["status"] == "succeeded"
    assert owner.read()[0].execution.committed_steps == ["model_service"]


def test_archive_response_loss_and_conflicting_immutable_summary(runtime, monkeypatch):
    owner, run = start(runtime)
    original = owner.bucket.write_json
    key = f"{runtime.prefix}/{run.run_id}/summary.json"
    def lose(key, value, **kwargs):
        result = original(key, value, **kwargs)
        if key.endswith("summary.json"):
            raise TimeoutError("response lost")
        return result
    monkeypatch.setattr(owner.bucket, "write_json", lose)
    owner.finalize(run.run_id, run.owner_token, None, None, succeeded=False, seal=lambda _: None)
    assert len(runtime.history()) == 1
    before = owner.read()
    record = owner.bucket.read_json(key)
    original(key, dict(record, attempt_no=9), if_generation_match=owner.bucket.get_metadata(key).generation)
    for check in [runtime.status, runtime.history]:
        with pytest.raises(ExecutionConflict, match="Conflicting"):
            check()
    with pytest.raises(ExecutionConflict, match="Conflicting"):
        acquire_local(owner, ["a"], ["a"], "full", None)
    assert owner.read() == before


def test_cleanup_restart_after_partial_delete(runtime, monkeypatch):
    from aigear.management import managed_io
    owner, run = start(runtime)
    e = owner.prepare_step(run.run_id, run.owner_token, "a")
    with owner.claim(run.run_id, run.owner_token, "a", e.step_attempt_token) as context:
        for name in ["one", "two"]:
            intent = managed_io.prepare_write(context, "feature/" + name)
            meta = owner.bucket.write_bytes("running/v1/" + intent.path, name.encode(),
                    if_generation_match="0", metadata={"aigear_write_id": intent.write_id})
            managed_io.finish_write(context, intent, meta)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    remove = managed_io._delete
    def interrupt(*args):
        remove(*args)
        raise OSError("after delete")
    preview = runtime.recover(run.run_id)
    with monkeypatch.context() as patch:
        patch.setattr(managed_io, "_delete", interrupt)
        with pytest.raises(OSError):
            runtime.recover(run.run_id, plan_id=preview["plan_id"])
    assert owner.read()[0].pending_step
    assert owner.bucket.read_bytes("running/v1/feature/two") == b"two"
    second = runtime.recover(run.run_id)
    assert runtime.recover(run.run_id, plan_id=second["plan_id"])["status"] == "failed"
    assert not owner.bucket.list_metadata("running/v1/feature/")


def test_summary_roundtrip_across_real_archive_writers(runtime):
    from pathlib import Path
    import json
    import subprocess
    from aigear.management.pipeline_runtime import archive, read_summary
    owner, run = start(runtime)
    manifest, generation = owner.read()
    manifest.execution.delivery_operations = {"模型": "operation-a", "abc": "operation-b"}
    owner._write(manifest, generation, "test")
    manifest = owner.finalize(run.run_id, run.owner_token, None, None, succeeded=False, seal=lambda _: None)
    key = f"{runtime.prefix}/{run.run_id}/summary.json"
    bridge = Path(__file__).resolve().parents[1] / "infrastructure/gcp/asset_protocol_bridge.mjs"
    def node(record=None):
        request = dict(action="archive", manifest=manifest.model_dump(mode="json"), record=record)
        return subprocess.run(["node", str(bridge)], input=json.dumps(request).encode(), capture_output=True)
    record = read_summary(owner.bucket, key)
    record["delivery_operations"] = dict(reversed(list(record["delivery_operations"].items())))
    record["started_at"] = record["started_at"].replace("Z", "000+00:00")
    assert node(record).returncode == 0
    assert node(dict(record, attempt_no=10)).returncode != 0
    generated = json.loads(node().stdout)["result"]
    meta = owner.bucket.write_json(key, generated, if_generation_match=owner.bucket.get_metadata(key).generation)
    archive(owner.bucket, manifest)
    assert owner.bucket.get_metadata(key).generation == meta.generation


def test_lost_step_commit_response_never_replays_or_marks_failure(runtime, monkeypatch):
    original = RunOwnership._write
    commits = []
    def lose(self, manifest, generation, phase):
        result = original(self, manifest, generation, phase)
        if phase == "commit":
            commits.append(result.execution.step_attempt_token)
            raise TimeoutError("CAS response lost")
        return result
    monkeypatch.setattr(RunOwnership, "_write", lose)
    calls = []
    for _ in range(2):
        assert run_local_pipeline("v1", runtime.config, ["a", "b"], calls.append, key="once",
                                  fingerprint="fixed", versions=VERSIONS) == "succeeded"
    assert calls == ["a", "b"]
    assert len(set(commits)) == len(commits) == 2
    assert runtime.history()[0]["committed_steps"] == calls


def test_result_reader_rejects_implicit_workspace_version(runtime):
    from aigear.management.pipeline_runtime import read_run_result
    from aigear.management.asset_errors import IntegrityError
    owner, run = start(runtime)
    manifest, generation = owner.read()
    assert read_run_result(owner.bucket, "v1", run.run_id)["source"] == "workspace"
    data = manifest.model_dump(mode="json")
    data.pop("schema_version")
    owner.bucket.write_json(owner.key, data, if_generation_match=generation)
    with pytest.raises(IntegrityError):
        read_run_result(owner.bucket, "v1", run.run_id)


def test_resumed_step_must_confirm_required_input_before_commit(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    versions = {**VERSIONS, "sources": {"rows": "42"}, "required_inputs": {"a": ["rows"]}}
    run = acquire_local(owner, ["a"], ["a"], "full", "fixed", versions=versions)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    runtime.input_resolver = lambda version: {"rows": "42"}
    calls = []
    preview = runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append)
    with pytest.raises(ExecutionConflict, match="not confirmed"):
        runtime.resume(run.run_id, fingerprint="fixed", execute=calls.append, plan_id=preview["plan_id"])
    assert calls == ["a"]
    assert runtime.status()["status"] == "failed"
    assert runtime.history()[0]["committed_steps"] == []
