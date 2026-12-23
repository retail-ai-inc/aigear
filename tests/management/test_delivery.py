import json
import pytest
from aigear import AssetManager
from aigear.cli.assets import main
from aigear.management.asset_errors import (
    SnapshotConflict,
    OperationIncomplete,
    ExecutionConflict,
    IntegrityError,
)
from aigear.management.release import read_release
from tests.gcs_service import GCSService
from tests.management.test_assets_snapshots import produce, project


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gcs = GCSService(monkeypatch)
    return AssetManager("v1", project_id="project", bucket_name="train", release_bucket_name="release"), gcs


def snapshot(a, files):
    from types import SimpleNamespace
    from aigear.common.asset_runtime import workflow_step
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id=a.project_id,
        bucket=SimpleNamespace(on=True, train_bucket=SimpleNamespace(bucket_name=a.bucket_name))))
    with workflow_step(a.pipeline_version, "training", config):
        scope = a.switch("training")
        for name, data in files.items():
            scope.get_local_path(name).write_bytes(data)
            scope.upload(name)
    return a.register().asset_id


def publish_file(a, f):
    return a.register_to_release_gcs(asset_id=snapshot(a, {f.name: f.read_bytes()}))


def test_snapshot_and_metadata(cloud):
    a, gcs = cloud
    run = snapshot(a, {"x": b"data"})
    snap = a.register(description="baseline", tags={"a": "1", "b": "2"}, metrics={"x": 0.95})
    assert a.register() == snap == a.list(tags={"a": "1"})[0]
    with pytest.raises(SnapshotConflict):
        a.register(description="different")
    before = gcs.sequence
    plan = a.register_to_release_gcs(asset_id=run, dry_run=True)
    assert before == gcs.sequence
    newer = snapshot(a, {"x": b"new"})
    with pytest.raises(SnapshotConflict):
        a.register_to_release_gcs(expected_plan_id=plan.plan_id)
    a.register_to_release_gcs(asset_id=run, expected_plan_id=plan.plan_id)
    assert read_release(a._release_bucket, "v1").files["x"] == b"data"
    a.register_to_release_gcs(asset_id=newer)
    assert read_release(a._release_bucket, "v1").files["x"] == b"new"
    assert not a.retire(1).retired
    assert a.get(run).tags == snap.tags
    a.rollback_release()
    assert read_release(a._release_bucket, "v1").manifest.root.asset_id == run


@pytest.mark.parametrize(
    "metadata",
    [
        {"tags": {"password": "123"}},
        {"description": "Bearer abc"},
        {"metrics": {"x": True}},
        {"metrics": {"x": float("nan")}},
        {"metrics": {"x": float("inf")}},
        {"tags": {"x": 4}},
        {"description": "x" * 16385},
    ],
)
def test_bad_registration_no_io(cloud, metadata):
    a, gcs = cloud
    with pytest.raises(ValueError):
        a.register(**metadata)
    assert not gcs.objects


def test_registration_lost_response(project, monkeypatch):
    config, manager, a = project
    produce(config, manager)
    a.register()
    write = a._bucket.write_json

    def fault(key, value, **options):
        if key.startswith("runtime/registrations/") and value["identity"]:
            raise OSError("interrupted")
        return write(key, value, **options)

    with monkeypatch.context() as patch:
        patch.setattr(a._bucket, "write_json", fault)
        with pytest.raises(OSError):
            a.register(description="baseline")
    assert a.list() == []
    assert a.register(description="baseline") == a.register()


def test_staging_failure_and_relocated_resume(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "model"
    f.write_bytes(b"one")
    run = snapshot(a, {"model": b"one"})
    with monkeypatch.context() as patch:

        def fail(*args, **kw):
            raise OSError("upload offline")

        patch.setattr(a._bucket, "copy_blob", fail)
        with pytest.raises(OperationIncomplete) as error:
            a.register_to_release_gcs(asset_id=run)
    operation = error.value.operation_id
    assert not a._release_bucket.list_metadata("v1/")
    f.write_bytes(b"changed")
    with pytest.raises(TypeError):
        a.resume_release(operation, source=f)
    f.write_bytes(b"one")
    assert a.resume_release(operation).operation_id == operation


def test_crash_requires_proof(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "model"
    f.write_bytes(b"one")

    run = snapshot(a, {"model": b"one"})
    def crash(*args, **kw):
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(a._bucket, "copy_blob", crash)
        with pytest.raises(KeyboardInterrupt):
            a.register_to_release_gcs(asset_id=run)
    op = a._release_bucket.read_json("_aigear/releases/targets.json")["targets"]["v1"]
    owner = a.release_status(op)["owner"]
    with pytest.raises(ExecutionConflict):
        a.resume_release(op)
    assert a.resume_release(op, confirm_stopped=lambda token: token == owner).operation_id == op


def test_rollback_interrupted(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "x"
    for v in (b"1", b"2"):
        f.write_bytes(v)
        publish_file(a, f)
    orig = a._release_bucket.copy_blob

    def interrupt(src, dest, **opts):
        if dest == "v1/x":
            raise OSError("interrupted")
        return orig(src, dest, **opts)

    with monkeypatch.context() as patch:
        patch.setattr(a._release_bucket, "copy_blob", interrupt)
        with pytest.raises(OperationIncomplete) as err:
            a.rollback_release()
        with pytest.raises(OperationIncomplete):
            read_release(a._release_bucket, "v1")
    a.resume_release(err.value.operation_id)
    assert read_release(a._release_bucket, "v1").files["x"] == b"1"


@pytest.mark.parametrize("key", ["backup/v1/m", "v1/m", "v1/manifest.json"])
def test_resume_offline(cloud, tmp_path, monkeypatch, key):
    a, _ = cloud
    f = tmp_path / "m"
    f.write_bytes(b"first")
    publish_file(a, f)
    f.write_bytes(b"second")
    bucket = a._release_bucket
    method = "write_bytes" if key.endswith("json") else "copy_blob"
    original = getattr(bucket, method)

    def interrupt(*args, **kw):
        result = original(*args, **kw)
        if (args[1] if method == "copy_blob" else args[0]) == key:
            raise OSError("lost response")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(bucket, method, interrupt)
        with pytest.raises(OperationIncomplete) as failure:
            publish_file(a, f)
    with pytest.raises(ExecutionConflict):
        a.register_to_release_gcs(path="v1/child")
    f.unlink()
    op = failure.value.operation_id
    assert a.resume_release(op).operation_id == op
    assert a.resume_release(op).operation_id == op
    assert read_release(bucket, "v1").files == {"m": b"second"}
    a.rollback_release()
    assert read_release(bucket, "v1").files == {"m": b"first"}


@pytest.mark.parametrize("arg", ["--source", "--source-map", "--snapshot-id", "--primary-type"])
def test_removed_sources_fail_closed(cloud, arg, capsys):
    a, _ = cloud
    with pytest.raises(SystemExit):
        main(["register-to-release-gcs", "--version", "v1", arg, "sensitive", "--json"])
    assert "sensitive" not in capsys.readouterr().out
    assert not hasattr(a, "publish_to_release_bucket") and not hasattr(a, "publish")
    with pytest.raises(TypeError):
        a.register_to_release_gcs(source="gs://other/key")


def test_local_skip(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(AssetManager, "from_config", lambda v: AssetManager(v, bucket_name="train", bucket_on=False))
    for args in [["register-to-release-gcs", "--dry-run"], ["rollback"], ["purge-trash", "--older-than-days", "10"]]:
        assert main([*args, "--version", "v1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "skipped"


def test_unmanaged_target_and_generation_drift_fail_before_writes(cloud, tmp_path):
    a, gcs = cloud
    f = tmp_path / "m"
    f.write_bytes(b"model")
    publish_file(a, f)
    a.register_to_release_gcs()
    a._release_bucket.write_bytes("v1/m", b"model")
    before = gcs.sequence
    with pytest.raises(IntegrityError):
        a.register_to_release_gcs()
    assert gcs.sequence == before
    a._release_bucket.write_bytes("new/unmanaged", b"keep")
    before = gcs.sequence
    with pytest.raises(ExecutionConflict):
        a.register_to_release_gcs(path="v1/new")
    assert gcs.sequence == before
