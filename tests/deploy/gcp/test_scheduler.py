import json
from datetime import datetime, timezone
import pytest
from unittest.mock import patch

from aigear.deploy.gcp.scheduler import Scheduler, _build_step_message, _build_messages


@pytest.mark.parametrize("scope,steps", [("full", ["fetch", "fit", "model_service"]), ("single", ["fit"])])
def test_scheduler_wire(scope, steps):
    from types import SimpleNamespace as NS
    from aigear.deploy.gcp import scheduler as module
    cfg = {name: {"pipeline_step": "mod.task", "resources": {"vm_name": "job"}} for name in ["fetch", "fit"]}
    cfg["model_service"] = {"release": True, "model_class_path": "pkg.mod.Model", "resources": {"vm_name": "svc"}}
    cfg["runtime"] = {"training_step": "fit"}
    buckets = NS(train_bucket=NS(bucket_name="bucket"), release_bucket=NS(bucket_name="published"))
    gcp = NS(kubernetes=NS(cluster_name="test"), location="zone", bucket=buckets)
    with patch.object(module.AigearConfig, "get_config", return_value=NS(gcp=gcp)), patch.object(
        module.PipelinesConfig, "get_version_config", return_value=cfg
    ), patch.object(module.AppConfig, "project_name", return_value="test"), patch.object(
        module, "get_image_path", return_value="image:latest"
    ):
        tasks = _build_messages("v1", steps, scope=scope)
        assert [task["step_name"] for task in tasks] == steps
        for task in tasks:
            assert task.get("release_bucket") == ("published" if task["step_name"] == "model_service" else None)
            assert task["scope"] == scope and task["expected_steps"] == ["fetch", "fit"]
            assert task["training_step"] == "fit" and task["train_bucket"] == "bucket"
            assert not set(task) & {"runtime_v2", "run_id", "owner_token", "step_attempt_token"}
        import os
        import subprocess
        from pathlib import Path
        suite = Path(__file__).parents[2] / "infrastructure/gcp/asset_protocol.test.mjs"
        subprocess.run(["node", "--test", "--test-name-pattern=generated scheduler payload", str(suite)],
                       env={**os.environ, "AIGEAR_TEST_QUEUE": json.dumps(tasks)}, check=True)
        cfg["model_service"]["release"] = False
        assert len(_build_messages("v1", ["fit", "model_service"])) == 1


def _make_scheduler(**kwargs):
    defaults = dict(
        name="my-job",
        location="asia-northeast1",
        project_id="my-project",
        schedule="0 9 * * *",
        topic_name="my-topic",
        message={"key": "value"},
        time_zone="Asia/Tokyo",
    )
    defaults.update(kwargs)
    return Scheduler(**defaults)


# ── Scheduler.create ──────────────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_create_builds_pubsub_command(mock_run_sh):
    mock_run_sh.return_value = "created"
    s = _make_scheduler()
    s.create()
    cmd = mock_run_sh.call_args[0][0]
    assert "scheduler" in cmd
    assert "jobs" in cmd
    assert "create" in cmd
    assert "pubsub" in cmd
    assert "my-job" in cmd


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_create_serializes_message_as_json(mock_run_sh):
    mock_run_sh.return_value = "created"
    s = _make_scheduler(message={"key": "value"})
    s.create()
    cmd = mock_run_sh.call_args[0][0]
    msg_idx = cmd.index("--message-body") + 1
    assert json.loads(cmd[msg_idx]) == {"key": "value"}


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_create_includes_schedule_and_topic(mock_run_sh):
    mock_run_sh.return_value = "created"
    s = _make_scheduler()
    s.create()
    cmd = mock_run_sh.call_args[0][0]
    assert "--schedule" in cmd
    assert "0 9 * * *" in cmd
    assert "--topic" in cmd
    assert "my-topic" in cmd


# ── Scheduler.describe ────────────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_describe_returns_exists_true_and_state_when_enabled(mock_run_sh):
    mock_run_sh.return_value = "state: ENABLED\nschedule: 0 9 * * *\ntimeZone: Asia/Tokyo"
    s = _make_scheduler()
    exists, state = s.describe()
    assert exists is True
    assert state == "ENABLED"


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_describe_returns_exists_false_when_not_found(mock_run_sh):
    mock_run_sh.return_value = "ERROR: NOT_FOUND"
    s = _make_scheduler()
    exists, state = s.describe()
    assert exists is False
    assert state == ""


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_describe_returns_exists_true_and_state_when_paused(mock_run_sh):
    mock_run_sh.return_value = "state: PAUSED\nschedule: 0 9 * * *"
    s = _make_scheduler()
    exists, state = s.describe()
    assert exists is True
    assert state == "PAUSED"


# ── Scheduler.delete ──────────────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_delete_passes_yes_to_confirmation_prompt(mock_run_sh):
    mock_run_sh.return_value = "deleted"
    s = _make_scheduler()
    s.delete()
    positional_args = mock_run_sh.call_args[0]
    assert positional_args[1] == "yes\n"


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_delete_builds_correct_command(mock_run_sh):
    mock_run_sh.return_value = "deleted"
    s = _make_scheduler()
    s.delete()
    cmd = mock_run_sh.call_args[0][0]
    assert "jobs" in cmd
    assert "delete" in cmd
    assert "my-job" in cmd


# ── Scheduler.update ──────────────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_update_includes_schedule_and_topic(mock_run_sh):
    mock_run_sh.return_value = "updated"
    s = _make_scheduler()
    s.update()
    cmd = mock_run_sh.call_args[0][0]
    assert "update" in cmd
    assert "pubsub" in cmd
    assert "--schedule" in cmd
    assert "--topic" in cmd


# ── Scheduler.run ─────────────────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_run_builds_correct_command(mock_run_sh):
    mock_run_sh.return_value = ""
    s = _make_scheduler()
    s.run()
    cmd = mock_run_sh.call_args[0][0]
    assert "jobs" in cmd
    assert "run" in cmd
    assert "my-job" in cmd


# ── Scheduler.pause / resume ──────────────────────────────────────────────────

@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_pause_builds_correct_command(mock_run_sh):
    mock_run_sh.return_value = ""
    s = _make_scheduler()
    s.pause()
    cmd = mock_run_sh.call_args[0][0]
    assert "pause" in cmd
    assert "my-job" in cmd


@patch("aigear.deploy.gcp.scheduler.run_sh")
def test_resume_builds_correct_command(mock_run_sh):
    mock_run_sh.return_value = ""
    s = _make_scheduler()
    s.resume()
    cmd = mock_run_sh.call_args[0][0]
    assert "resume" in cmd
    assert "my-job" in cmd


# ── _build_step_message ───────────────────────────────────────────────────────

def test_build_step_message_includes_docker_image_and_version():
    step_config = {"resources": {"vm_name": "my-vm"}}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="my-image:v1",
        gke_cluster="my-cluster",
        gke_zone="asia-northeast1",
    )
    assert msg["docker_image"] == "my-image:v1"
    assert msg["pipeline_version"] == "v1"


def test_build_step_message_includes_project_name_when_provided():
    step_config = {"resources": {"vm_name": "my-vm"}}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="my-image:v1",
        gke_cluster="my-cluster",
        gke_zone="asia-northeast1",
        project_name="demo",
    )
    assert msg["project_name"] == "demo"


def test_build_step_message_merges_resources():
    step_config = {"resources": {"vm_name": "my-vm", "spec": "e2-standard-4"}}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="img",
        gke_cluster="c",
        gke_zone="z",
    )
    assert msg["vm_name"] == "my-vm"
    assert msg["spec"] == "e2-standard-4"


def test_build_step_message_includes_step_name_for_workflow():
    step_config = {}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="img",
        gke_cluster="c",
        gke_zone="z",
        step_name="preprocess",
    )
    assert msg["step_name"] == "preprocess"


def test_build_step_message_omits_step_name_when_none():
    step_config = {}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="img",
        gke_cluster="c",
        gke_zone="z",
    )
    assert "step_name" not in msg


def test_build_step_message_includes_gke_fields_for_model_service():
    step_config = {"model_class_path": "my.module.MyModel", "resources": {}}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="ms-image:v1",
        gke_cluster="my-cluster",
        gke_zone="asia-northeast1",
        env="staging",
    )
    assert msg["model_class_path"] == "my.module.MyModel"
    assert msg["gke_cluster"] == "my-cluster"
    assert msg["gke_zone"] == "asia-northeast1"
    assert msg["env"] == "staging"


def test_build_step_message_omits_gke_fields_for_workflow_step():
    step_config = {"resources": {}}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="pl-image:v1",
        gke_cluster="my-cluster",
        gke_zone="asia-northeast1",
        step_name="preprocess",
    )
    assert "gke_cluster" not in msg
    assert "gke_zone" not in msg
    assert "model_class_path" not in msg


def test_build_step_message_includes_venv_when_provided():
    step_config = {}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="img",
        gke_cluster="c",
        gke_zone="z",
        venv="my-venv",
    )
    assert msg["venv"] == "my-venv"


def test_build_step_message_omits_venv_when_none():
    step_config = {}
    msg = _build_step_message(
        step_config=step_config,
        pipeline_version="v1",
        docker_image="img",
        gke_cluster="c",
        gke_zone="z",
    )
    assert "venv" not in msg
