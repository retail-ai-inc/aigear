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


def start(runtime):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a", "b"], ["a", "b"], "full", "revision")
    return owner, run


def test_empty_status_is_readonly(runtime, tmp_path):
    assert runtime.status()["status"] == "idle"
    assert runtime.history() == []
    assert not list(tmp_path.iterdir())


def test_duplicate_and_history(runtime):
    calls = []

    def invoke(key, revision="fixed"):
        return run_local_pipeline("v1", runtime.config, ["a"], calls.append, fingerprint=revision, key=key)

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
    assert owner.read()[0].pending_step.writes


def test_explicit_pure_step_replay_rotates_attempt(runtime, monkeypatch):
    owner = RunOwnership(training_bucket(runtime.config, "v1"), "v1")
    run = acquire_local(owner, ["a"], ["a"], "full", "fixed", replayable_steps=["a"])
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
    assert acquire_local(owner, ["a"], ["a"], "full", "fixed", key="daily") == "waiting"
    assert runtime.status()["committed_steps"] == []
