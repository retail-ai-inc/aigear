import json
from pathlib import Path

import pytest

from aigear import AssetManager, Assets
from aigear.cli.assets import main
from aigear.db import bucket as storage
from aigear.management.asset_errors import (
    ExecutionConflict,
    IntegrityError,
    InvalidArtifact,
    OperationIncomplete,
    SnapshotConflict,
)
from aigear.management.delivery import Publisher
from tests.management.test_assets_snapshots import project, produce
from tests.management.test_delivery import cloud, snapshot


def publish(a, data):
    return a.register_to_release_gcs(asset_id=snapshot(a, {"model": data}))


def remove(bucket, name):
    bucket.delete(name, if_generation_match=bucket.get_metadata(name).generation)


def test_interrupted_publisher_rechecks_backup(cloud, monkeypatch, capsys):
    a, _ = cloud
    publish(a, b"old")
    install = Publisher.install

    def interrupt(self, backup=False):
        if not backup:
            raise OSError("interrupt")
        return install(self, backup)

    with monkeypatch.context() as patch:
        patch.setattr(Publisher, "install", interrupt)
        with pytest.raises(OperationIncomplete) as err:
            publish(a, b"new")
    b = a._release_bucket
    remove(b, "backup/v1/model")
    monkeypatch.setattr(AssetManager, "from_config", lambda v: a)
    assert main(["resume", "--version", "v1", "--operation-id", err.value.operation_id, "--json"]) == 5
    report = json.loads(capsys.readouterr().out)
    assert report["error_code"] == "BACKUP_INTEGRITY_FAILED" and not report["recoverable"]
    assert b.read_bytes("v1/model") == b"old"


def test_rollback_missing_member_but_not_foreign_generation(cloud):
    a, _ = cloud
    publish(a, b"old")
    publish(a, b"new")
    b = a._release_bucket
    remove(b, "v1/model")
    plan = a.rollback_release(dry_run=True)
    b.write_bytes("v1/model", b"foreign")
    with pytest.raises((IntegrityError, SnapshotConflict)):
        a.rollback_release(expected_plan_id=plan.plan_id)
    assert b.read_bytes("v1/model") == b"foreign"
    remove(b, "v1/model")
    assert a.rollback_release(expected_plan_id=plan.plan_id).status == "completed"
    assert b.read_bytes("v1/model") == b"old"
    remove(b, "v1/model")
    assert a.rollback_release().status == "completed"


def test_reader_conflict_no_intent(project):
    cfg, m, _ = project
    produce(cfg, m)
    a = AssetManager("v1", project_id="project", bucket_name="train")
    snap = a.register()
    with a.read_session(), pytest.raises(ExecutionConflict):
        a.register(tags={"attempt": "rejected"})
    assert a.list() == [snap]
    assert a.register(tags={"attempt": "ok"}).tags == {"attempt": "ok"}


def test_source_identity_in_plan(cloud):
    a, _ = cloud
    first, second = [snapshot(a, {"m": b"identical"}) for _ in range(2)]
    plan = a.register_to_release_gcs(asset_id=first, dry_run=True)
    assert plan.root.asset_id == first and str(Path.cwd()) not in plan.model_dump_json()
    with pytest.raises(SnapshotConflict):
        a.register_to_release_gcs(asset_id=second, expected_plan_id=plan.plan_id)
    a.register_to_release_gcs(asset_id=first)
    assert a.register_to_release_gcs(asset_id=second).status == "completed"


def test_oversized_preflight_no_writes(cloud, monkeypatch):
    a, gcs = cloud
    snapshot(a, {"x": b"x"})
    a.download_snapshot()
    # Bound the delivery document independently of the input manifest size.
    from types import SimpleNamespace
    monkeypatch.setattr("aigear.management.delivery.storage", SimpleNamespace(MANIFEST_LIMIT=300))
    for preview in [True, False]:
        with pytest.raises((InvalidArtifact, IntegrityError)):
            a.register_to_release_gcs(dry_run=preview)
    assert not a._release_bucket.list_metadata("v1/")


def test_v1_cannot_claim_v2_target(cloud):
    a, _ = cloud
    with pytest.raises(ValueError):
        a.register_to_release_gcs(path="v2")
    with pytest.raises(TypeError):
        a.register_to_release_gcs(version="v2")


def test_linear_control_writes_and_scoped_listing(cloud, monkeypatch):
    a, _ = cloud
    b = a._release_bucket
    write = b.write_bytes
    listing = b.list_metadata
    volumes = []

    def measured(key, data, **kw):
        if key.startswith("_aigear/"):
            volumes.append(len(data))
        return write(key, data, **kw)

    def scoped(prefix=""):
        assert prefix
        return listing(prefix)

    monkeypatch.setattr(b, "write_bytes", measured)
    monkeypatch.setattr(b, "list_metadata", scoped)
    totals = []
    for n in (10, 100):
        root = Path(f"models{n}")
        root.mkdir()
        for i in range(n):
            (root / f"m{i:03}").write_bytes(b"x")
        volumes.clear()
        a.register_to_release_gcs(asset_id=snapshot(a, {f.name: f.read_bytes() for f in root.iterdir()}), path="v1/" + root.name)
        totals.append(sum(volumes))
    print("Control payloads", totals)
    assert totals[1] < 12 * totals[0]


def test_metadata_retry_is_bound_to_frozen_operation(project, monkeypatch):
    cfg, m, a = project
    produce(cfg, m)
    write = a._bucket.write_json

    def fail(key, value, **opts):
        if key.startswith("runtime/registrations/"):
            raise OSError("lost connection")
        return write(key, value, **opts)

    with monkeypatch.context() as patch:
        patch.setattr(a._bucket, "write_json", fail)
        with pytest.raises(OperationIncomplete) as err:
            a.register(tags={"model": "lr"})
    with pytest.raises(SnapshotConflict):
        a.register(tags={"model": "other"})
    assert a.list() == []
    snap = a.register()
    assert snap.tags == {"model": "lr"}
    sidecar = a._bucket.read_json(f"runtime/registrations/v1/{snap.run_id}.json")
    assert sidecar["operation_id"] == err.value.operation_id
    assert a.list() == [snap]


def test_sparse_metadata_does_not_probe_each_run(project, monkeypatch):
    cfg, manager, a = project
    for val in range(4):
        produce(cfg, manager, data=str(val).encode())
        a.register()
    last = a.register(tags={"algorithm": "lr"})
    orig = a._bucket.get_metadata

    def metadata(key):
        assert not key.startswith("runtime/registrations/")
        return orig(key)

    monkeypatch.setattr(a._bucket, "get_metadata", metadata)
    assert a.list(tags=last.tags) == [last]


def test_changed_backup_manifest_generation_blocks_resume(cloud, monkeypatch):
    a, _ = cloud
    publish(a, b"one")
    install = Publisher.install

    def interrupt(self, backup=False):
        if not backup:
            raise OSError("interrupted")
        return install(self, backup)

    with monkeypatch.context() as patch:
        patch.setattr(Publisher, "install", interrupt)
        with pytest.raises(OperationIncomplete) as err:
            publish(a, b"two")
    b = a._release_bucket
    key = "backup/v1/manifest.json"
    b.write_bytes(key, b.read_bytes(key), if_generation_match=b.get_metadata(key).generation)
    with pytest.raises(OperationIncomplete):
        a.resume_release(err.value.operation_id)
    state = a.release_status(err.value.operation_id)
    assert state["error_code"] == "BACKUP_INTEGRITY_FAILED"
    assert not state["backup_available"] and not state["recoverable"]
    assert b.read_bytes("v1/model") == b"one"


def test_cli_parser_does_not_echo_private_values(capsys):
    with pytest.raises(SystemExit) as code:
        main(["publish", "--version", "v1", "--json", "--bad-option", "sensitive"])
    assert code.value.code == 2
    out = capsys.readouterr()
    assert not out.err and "sensitive" not in out.out
    assert json.loads(out.out)["error_code"] == "INVALID_ARGUMENT"


def test_metadata_retry_rejects_replaced_manifest(project, monkeypatch):
    cfg, model, a = project
    produce(cfg, model)
    from aigear.management.registration import Registration

    def fail(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Registration, "begin", fail)
        with pytest.raises(OperationIncomplete):
            a.register(tags={"model": "lr"})
    meta, _ = a._snapshots()[0]
    a._bucket.write_bytes(meta.name, a._bucket.read_bytes(meta.name), if_generation_match=meta.generation)
    with pytest.raises(SnapshotConflict, match="generation"):
        a.register()


def test_aborted_first_publish_releases_prefix(cloud, monkeypatch):
    a, _ = cloud

    def fail(self):
        raise SnapshotConflict("source changed")

    with monkeypatch.context() as patch:
        patch.setattr(Publisher, "prepare", fail)
        with pytest.raises(SnapshotConflict):
            publish(a, b"invalidated")
    a.register_to_release_gcs(path="v1/child")


def test_status_requires_frozen_plan_generation(cloud):
    from aigear.management.delivery import ROOT

    a, _ = cloud
    op = publish(a, b"data").operation_id
    key = f"{ROOT}/{op}/operation.json"
    bucket = a._release_bucket
    state = bucket.read_json(key)
    state["plan_generation"] = None
    bucket.write_json(key, state, if_generation_match=bucket.get_metadata(key).generation)
    with pytest.raises(IntegrityError):
        a.release_status(op)


@pytest.mark.parametrize("replace", [False, True])
def test_resume_after_manifest_commit_checks_identity(cloud, monkeypatch, replace):
    a, _ = cloud
    install = Publisher.install

    def interrupt(self, backup=False):
        install(self, backup)
        raise OSError("commit response lost")

    with monkeypatch.context() as patch:
        patch.setattr(Publisher, "install", interrupt)
        with pytest.raises(OperationIncomplete) as failure:
            publish(a, b"new")
    op = failure.value.operation_id
    if not replace:
        assert a.resume_release(op).operation_id == op
        return
    b = a._release_bucket
    key = "v1/manifest.json"
    meta = b.get_metadata(key)
    group = b.read_json(key)
    group["pipeline_version"] = "v2"
    b.write_bytes(key, json.dumps(group).encode(), metadata=meta.metadata, if_generation_match=meta.generation)
    with pytest.raises(OperationIncomplete) as error:
        a.resume_release(op)
    assert isinstance(error.value.__cause__, SnapshotConflict)
