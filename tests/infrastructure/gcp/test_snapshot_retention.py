"""Cross-process retention against the fake service or an opt-in staging bucket."""
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from aigear import Assets
from aigear.common.asset_runtime import workflow_step, seal_run
from aigear.common.config import AppConfig
from aigear.management.asset import AssetManagement
from aigear.management.manifest import WorkspaceManifest
from aigear.management.retention import cloud_retire


def test_cloud_retention(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    version = "retention-" + uuid4().hex
    live = os.getenv("AIGEAR_RETENTION_STAGING") == "1"
    project, name = "ssc-ape-staging", "test-sklearn-pipeline"
    if not live:
        from tests.gcs_service import GCSService
        GCSService(monkeypatch)
        project, name = "project", "train"
    train = SimpleNamespace(bucket_name=name, keep_latest=None, trash_retention_days=30)
    settings = SimpleNamespace(on=True, train_bucket=train)
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id=project, bucket=settings, logging=False))
    monkeypatch.setattr(AppConfig, "aigear", lambda: config)
    assets = Assets(version, project_id=project, bucket_name=name)
    manager = AssetManagement(version, "feature", project_id=project, bucket_name=name, bucket_on=True)
    owner = assets._ownership()
    bridge = Path(__file__).with_name("asset_protocol_bridge.mjs")
    prefixes = [f"{root}/{version}/" for root in ("assets", "trash", "runtime", "running",
                "runtime/references", "runtime/registrations", "trash/registrations")]
    if live:
        bucket = owner.bucket.bucket_client.get_bucket(name)
        assert str(bucket.project_number) == "200251827214" and not bucket.versioning_enabled
        assert not any(list(bucket.list_blobs(prefix=p, max_results=1)) for p in prefixes)
        print("isolated staging version", version, flush=True)

    def node(**request):
        manifest, generation = owner.read()
        result = subprocess.run(["node", str(bridge)], input=json.dumps(dict(request,
            manifest=manifest.model_dump(mode="json"))), capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        validated = WorkspaceManifest.model_validate(data["manifest"])
        owner.bucket.write_json(owner.key, validated.model_dump(mode="json"), if_generation_match=generation)
        return data["result"]

    try:
        with workflow_step(version, "train", config, training_step="train"):
            manager.get_local_path("x").write_bytes(b"previous")
            manager.upload("x")
            previous = assets.register_snapshot()
        assert "keep_latest" not in owner.read()[0].execution.model_dump()
        train.keep_latest = 2
        task = dict(pipeline_version=version, run_id=uuid4().hex, train_bucket=name,
                    run_started_at_utc=datetime.now(timezone.utc).isoformat(), training_step="train")
        identity = None
        for step in ("prepare", "train"):
            identity = node(action="dispatch", task=dict(task, step_name=step), previous=identity)
            for key in ("run_id", "owner_token", "step_attempt_token", "step_name", "pipeline_version", "train_bucket"):
                monkeypatch.setenv("AIGEAR_" + key.upper(), identity[key])
            with workflow_step(version, step, config):
                if step == "prepare":
                    assets.set_keep_latest(1)
                else:
                    manager.get_local_path("x").write_bytes(b"current")
                    manager.upload("x")
                    current = assets.register_snapshot()
        manifest, _ = owner.read()
        assert manifest.execution.keep_latest == 1
        assert len(assets.list()) == 2
        def callback(_):
            seal_run(owner.bucket, manifest)
            node(action="terminal", identity=identity, succeeded=True)
        monkeypatch.setattr("aigear.management.retention.time", SimpleNamespace(sleep=callback))
        monkeypatch.setenv("AIGEAR_STEP_ATTEMPT_TOKEN", "stale")
        cloud_retire()
        assert len(assets.list()) == 2
        monkeypatch.setenv("AIGEAR_STEP_ATTEMPT_TOKEN", identity["step_attempt_token"])
        cloud_retire()
        cloud_retire()
        assert [s.run_id for s in assets.list()] == [current.run_id]
        assert [s.run_id for _, s in assets._snapshots(("trash",))] == [previous.run_id]
        assert owner.read()[0].execution.status == "succeeded"
    finally:
        if live:
            for prefix in prefixes:
                for blob in bucket.list_blobs(prefix=prefix):
                    assert blob.name.startswith(prefix)
                    blob.delete(if_generation_match=blob.generation)
            assert not any(list(bucket.list_blobs(prefix=p, max_results=1)) for p in prefixes)
            print("verified cleanup", version, flush=True)
        owner.bucket.close()
