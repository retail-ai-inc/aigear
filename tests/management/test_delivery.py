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


def test_directory_mapping_and_rollback(cloud, tmp_path):
    a, gcs = cloud
    root = tmp_path / "model"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "m").write_bytes(b"model")
    (root / ".hidden").write_bytes(b"info")
    publish = a.publish_to_release_bucket
    plan = publish(source=root, dry_run=True)
    assert not gcs.objects and plan.added == (".hidden", "nested/m")
    assert str(tmp_path) not in plan.model_dump_json()
    first = publish(source=root, expected_plan_id=plan.plan_id)
    before = gcs.sequence
    assert publish(source=root).status == "unchanged" and before == gcs.sequence
    assert a.release_status(first.operation_id)["phase"] == "completed"
    with pytest.raises(SnapshotConflict):
        publish(source=root, expected_plan_id=plan.plan_id)
    a._bucket.write_bytes("models/m", b"new")
    publish(source={"renamed": root / ".hidden", "m": "gs://train/models/m"})
    assert read_release(a._release_bucket, "v1").files == {"renamed": b"info", "m": b"new"}
    plan = a.rollback_release(dry_run=True)
    assert set(plan.removed) == {"renamed", "m"}
    a.rollback_release(expected_plan_id=plan.plan_id)
    assert read_release(a._release_bucket, "v1").files == {"nested/m": b"model", ".hidden": b"info"}
    assert a.rollback().status == "unchanged"
    assert not any(k.startswith("running/") or "/files/" in k for _, k in gcs.objects)


def test_snapshot_and_metadata(project):
    config, manager, assets = project
    a = AssetManager("v1", project_id="project", bucket_name="train", release_bucket_name="release")
    produce(config, manager)
    data = dict(description="baseline", tags={"a": "1", "b": "2"}, metrics={"x": 0.95})
    snap = a.register(**data)
    assert a.register(**data) == snap
    assert a.list(tags={"a": "1"}) == [snap] and not a.list(tags={"b": "3"})
    with pytest.raises(SnapshotConflict):
        a.register(description="different")
    selection = dict(snapshot_id=snap.run_id, primary_type="feature")
    plan = a.publish_to_release_bucket(**selection, dry_run=True)
    produce(config, manager, data=b"new")
    a.publish_to_release_bucket(**selection, expected_plan_id=plan.plan_id)
    assert read_release(a._release_bucket, "v1").files["x"] == b"data"
    a.publish_to_release_bucket(primary_type="feature")
    assert read_release(a._release_bucket, "v1").files["x"] == b"new"
    a.register()
    a.retire(1)
    assert a.list(include_trash=True, tags={"b": "2"})[0].location == "trash"
    with pytest.raises(SnapshotConflict):
        a.publish_to_release_bucket(**selection)
    a.restore(snap.run_id)
    assert a.get(snap.run_id).tags == data["tags"]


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
    with pytest.raises(OperationIncomplete):
        a.list()
    assert a.register(description="baseline") == a.register()


def test_v1_backup_and_schema(project, tmp_path):
    config, manager, legacy = project
    legacy._release_name = "release"
    from aigear.management.asset import AssetManagement

    model = AssetManagement("v1", "training", project_id="project", bucket_name="train", bucket_on=True)
    produce(config, model)
    legacy.publish()
    a = AssetManager("v1", project_id="project", bucket_name="train", release_bucket_name="release")
    path = tmp_path / "next"
    path.write_bytes(b"new")
    a.publish_to_release_bucket(source=path)
    a.rollback()
    assert read_release(a._release_bucket, "v1").files == {"x": b"data"}
    obj = a._release_bucket.read_json("v1/manifest.json")
    obj["policy"] = '[9,"local","training",[]]'
    a._release_bucket.write_json("v1/manifest.json", obj)
    with pytest.raises(IntegrityError):
        read_release(a._release_bucket, "v1")


def test_staging_failure_and_relocated_resume(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "model"
    f.write_bytes(b"one")
    with monkeypatch.context() as patch:

        def fail(*args, **kw):
            raise OSError("upload offline")

        patch.setattr(a._release_bucket, "upload", fail)
        with pytest.raises(OperationIncomplete) as error:
            a.publish_to_release_bucket(source=f)
    operation = error.value.operation_id
    assert not a._release_bucket.list_metadata("v1/")
    f.write_bytes(b"changed")
    with pytest.raises(SnapshotConflict):
        a.resume_release(operation, source=f)
    f.write_bytes(b"one")
    assert a.resume_release(operation, source=f).operation_id == operation


def test_crash_requires_proof(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "model"
    f.write_bytes(b"one")

    def crash(*args, **kw):
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(a._release_bucket, "upload", crash)
        with pytest.raises(KeyboardInterrupt):
            a.publish_to_release_bucket(source=f)
    op = a._release_bucket.read_json("_aigear/releases/targets.json")["targets"]["v1"]
    owner = a.release_status(op)["owner"]
    with pytest.raises(ExecutionConflict):
        a.resume_release(op, source=f)
    assert a.resume_release(op, source=f, confirm_stopped=lambda token: token == owner).operation_id == op


def test_rollback_interrupted(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    f = tmp_path / "x"
    for v in (b"1", b"2"):
        f.write_bytes(v)
        a.publish_to_release_bucket(source=f)
    orig = a._release_bucket.copy_blob

    def interrupt(src, dest, **opts):
        if dest == "v1/x":
            raise OSError("interrupted")
        return orig(src, dest, **opts)

    with monkeypatch.context() as patch:
        patch.setattr(a._release_bucket, "copy_blob", interrupt)
        with pytest.raises(OperationIncomplete) as err:
            a.rollback()
        with pytest.raises(OperationIncomplete):
            read_release(a._release_bucket, "v1")
    a.resume_release(err.value.operation_id)
    assert read_release(a._release_bucket, "v1").files["x"] == b"1"


@pytest.mark.parametrize("key", ["backup/v1/m", "v1/m", "v1/manifest.json"])
def test_resume_offline(cloud, tmp_path, monkeypatch, key):
    a, _ = cloud
    f = tmp_path / "m"
    f.write_bytes(b"first")
    a.publish_to_release_bucket(source=f)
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
            a.publish_to_release_bucket(source=f)
    with pytest.raises(ExecutionConflict):
        a.publish_to_release_bucket(path="v1/child", source=f)
    f.unlink()
    op = failure.value.operation_id
    assert a.resume_release(op).operation_id == op
    assert a.resume_release(op).operation_id == op
    assert read_release(bucket, "v1").files == {"m": b"second"}
    a.rollback()
    assert read_release(bucket, "v1").files == {"m": b"first"}


def test_gcs_pin_and_cli(cloud, monkeypatch, capsys, tmp_path):
    a, gcs = cloud
    monkeypatch.setattr(AssetManager, "from_config", lambda version: a)
    a._bucket.write_bytes("prefix/foo/x", b"1")
    source = "gs://train/prefix/"
    plan = a.publish_to_release_bucket(source=source, dry_run=True)
    assert main(["publish", "--version", "v1", "--source", source, "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["plan_id"] == plan.plan_id
    a._bucket.write_bytes("prefix/foo/x", b"1")
    before = gcs.sequence
    with pytest.raises(SnapshotConflict):
        a.publish_to_release_bucket(source=source, expected_plan_id=plan.plan_id)
    assert gcs.sequence == before
    mapping = tmp_path / "mapping.json"
    mapping.write_text('{"x":"a","x":"b"}')
    assert main(["publish", "--version", "v1", "--source-map", str(mapping), "--json"]) == 2


@pytest.mark.parametrize("source", ["", "http://x", "gs://bucket/", {}, {"a": "x", "A": "y"}, {"a": "dir/"}])
def test_invalid(cloud, source):
    a, gcs = cloud
    with pytest.raises(ValueError):
        a.publish_to_release_bucket(source=source)
    assert not gcs.objects


def test_local_skip(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = AssetManager("v1", bucket_name="train", bucket_on=False)
    monkeypatch.setattr(AssetManager, "from_config", lambda version: a)
    for cmd in [
        ["publish", "--source-map", "absent"],
        ["publish", "--source", "gs://bucket/p/", "--dry-run"],
        ["rollback", "--dry-run"],
        ["resume", "--operation-id", "op"],
        ["status", "--operation-id", "op"],
    ]:
        assert main([*cmd, "--version", "v1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "skipped"
    assert not list(tmp_path.iterdir())


def test_workspace_resume_does_not_require_training_bucket(project, monkeypatch):
    config, manager, _ = project
    produce(config, manager)
    a = AssetManager("v1", project_id="project", bucket_name="train", release_bucket_name="release")
    bucket = a._release_bucket
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise OSError("publisher lost connection")

        patch.setattr(bucket, "copy_blob", interrupted)
        with pytest.raises(OperationIncomplete) as error:
            a.publish_to_release_bucket(primary_type="feature")
    assert not a._ownership().read()[0].reader_tokens
    op = error.value.operation_id
    independent = AssetManager("v1", project_id="project", bucket_name="offline", release_bucket_name="release")

    def denied(*args):
        raise AssertionError("Unexpected workspace read")

    monkeypatch.setattr(independent, "_ownership", denied)
    assert independent.resume_release(op).operation_id == op
    with independent.read_release_files() as group:
        assert group.files["x"].read_bytes() == b"data"
    assert not group.files["x"].exists()


def test_cross_source_reservation(cloud, tmp_path, monkeypatch):
    a, _ = cloud
    a._bucket.write_bytes("model/x", b"two")
    f = tmp_path / "x"
    f.write_bytes(b"one")
    upload = a._release_bucket.upload
    other = AssetManager("v2", project_id="project", bucket_name="train", release_bucket_name="release")

    def competing(*args, **kwargs):
        for target in ("prod", "prod/live", "prod/live/sub", "Prod/LIVE"):
            with pytest.raises(ExecutionConflict):
                other.publish_to_release_bucket(source="gs://train/model/", path=target)
        return upload(*args, **kwargs)

    monkeypatch.setattr(a._release_bucket, "upload", competing)
    a.publish_to_release_bucket(source=f, path="prod/live")
    assert read_release(a._release_bucket, "prod/live").files == {"x": b"one"}


def test_cli_map_uses_map_parent_and_no_secret_in_errors(cloud, tmp_path, monkeypatch, capsys):
    a, _ = cloud
    monkeypatch.setattr(AssetManager, "from_config", lambda version: a)
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "m").write_bytes(b"model")
    (folder / "map.json").write_text('{"nested/m":"m"}')
    args = ["publish", "--version", "v1", "--source-map", "model/map.json", "--json"]
    assert main([*args, "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert main([*args, "--expected-plan-id", plan["plan_id"]]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed" and not report["backup_available"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    assert main([*args, "--expected-plan-id", plan["plan_id"]]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    # An unsafe object path is a path validation failure. Invalid combinations
    # are argument errors, even before the source is inspected.
    assert main(["publish", "--version", "v1", "--source", "gs://x/a?token=hide", "--json"]) == 3
    output = capsys.readouterr().out
    assert json.loads(output)["error"] == "InvalidAssetPath" and "hide" not in output
    assert main([*args, "--primary-type", "training"]) == 2


def test_unmanaged_target_and_generation_drift_fail_before_writes(cloud, tmp_path):
    a, gcs = cloud
    f = tmp_path / "m"
    f.write_bytes(b"model")
    a.publish_to_release_bucket(source=f)
    a._release_bucket.write_bytes("v1/m", b"model")
    before = gcs.sequence
    with pytest.raises(IntegrityError):
        a.publish_to_release_bucket(source=f)
    assert gcs.sequence == before
    a._release_bucket.write_bytes("new/unmanaged", b"keep")
    before = gcs.sequence
    with pytest.raises(SnapshotConflict):
        a.publish_to_release_bucket(source=f, path="new")
    assert gcs.sequence == before
