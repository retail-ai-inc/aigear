from enum import StrEnum
from types import SimpleNamespace

import pytest

from aigear import AssetActionStatus, AssetManager, AssetScope, AssetType, Assets
from aigear.common.asset_runtime import workflow_step
from aigear.common.config import AigearConfig
from aigear.management.asset_errors import IntegrityError, InvalidAssetPath
from aigear.management.release import read_release_files
from tests.gcs_service import GCSService


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bucket = SimpleNamespace(on=False, train_bucket=SimpleNamespace(bucket_name="train", trash_retention_days=30),
                             release_bucket=SimpleNamespace(bucket_name="release"))
    value = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id="project", bucket=bucket))
    monkeypatch.setattr(AigearConfig, "get_config", lambda: value)
    return value


class Custom(StrEnum):
    LEGACY = "feature"
    CURRENT = "features"
    OTHER = "explanation"


def test_switch_is_pure(config, tmp_path):
    manager = AssetManager.from_config("v1", data_type_enum=Custom)
    assert manager.switch(data_type=Custom.LEGACY).get_bucket_blob("x") == "running/v1/feature/x"
    assert manager.switch("features").list_files() == []
    with pytest.raises(TypeError):
        manager.switch(AssetType.FEATURES)
    with pytest.raises(TypeError):
        manager.switch("feature", data_type="feature")
    with pytest.raises(TypeError):
        AssetManager.from_config("v1", asset_type_enum=Custom, data_type_enum=Custom)
    for invalid in ("FEATURES", "feature/", "training", " features", ""):
        with pytest.raises(ValueError):
            AssetScope(manager, invalid)
    for invalid in ("aux", "running", "bad/type", "a.b", "UPPER"):
        with pytest.raises(InvalidAssetPath):
            AssetManager.from_config("v1", asset_type_enum=StrEnum("Bad", {"BAD": invalid}))
    for members in ({}, {"A": "x", "B": "x"}):
        with pytest.raises(ValueError):
            AssetManager.from_config("v1", asset_type_enum=StrEnum("Bad", members))
    for op in (manager.publish_model, manager.rollback_release, lambda: manager.restore("r"), lambda: manager.retire(1)):
        result = op()
        assert result.status is AssetActionStatus.SKIPPED and result.reason == "local_mode"
        assert result.release_uri is None
    with pytest.raises(ValueError):
        manager.publish_model(extra_files=["training/../x"])
    assert not list(tmp_path.iterdir())


def test_local_space_and_provenance(config, tmp_path):
    manager = AssetManager.from_config("v1", asset_type_enum=Custom)
    scopes = [manager.switch(k) for k in Custom]
    assert scopes[0].manager._bucket is scopes[1].manager._bucket
    for i in range(10):
        with workflow_step("v1", "transform", config, training_step="transform"):
            for j, scope in enumerate(scopes):
                path = scope.get_local_path("nested/x")
                path.write_bytes(bytes([i, j]))
                assert scope.upload("nested/x") == str(path)
                assert not scope.exists("nested/x")
        if i in (0, 9):
            snap = manager.register_snapshot()
            assert snap == manager.register_snapshot()
            assert "status" not in snap.model_dump()
            assert snap.uri == str(tmp_path / "asset/train/assets/v1" / snap.run_id)
    backups = Assets("v1", bucket_name="train", bucket_on=False).list(include_trash=True)
    assert len(backups) == 2
    files = [p for p in (tmp_path / "asset/train").rglob("*") if p.is_file()]
    assert len(files) == 9 and sum(p.stat().st_size for p in files) == 18
    for j, scope in enumerate(scopes):
        assert scope.list_files() == ["nested/x"]
        assert scope.get_metadata("nested/x").generation is None
        path = scope.download("nested/x")
        assert path == scope.get_local_path("nested/x")
        assert path.read_bytes() == bytes([9, j])
        assert (tmp_path / backups[-1].uri / scope.data_type / "nested/x").read_bytes() == bytes([0, j])
    path.write_bytes(b"xx")
    with pytest.raises(IntegrityError):
        scope.exists("nested/x")


def test_cloud_streams_each_time_and_releases_group(config, monkeypatch):
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    with AssetManager.from_config("v1") as manager:
        scope = manager.switch(AssetType.TRAINING)
        with workflow_step("v1", "fit", config, training_step="fit"):
            path = scope.get_local_path("x")
            path.write_bytes(b"model")
            assert scope.upload("x") == "gs://train/running/v1/training/x"
        assert not path.exists()
        client = scope.manager._bucket
        original = client.download
        calls = []

        def observe(*args, **kwargs):
            calls.append(kwargs["generation"])
            return original(*args, **kwargs)

        monkeypatch.setattr(client, "download", observe)
        path = scope.download("x")
        path.write_bytes(b"bad")
        assert scope.download("x").read_bytes() == b"model"
        assert calls == [scope.get_metadata("x").generation] * 2
        manager.register_snapshot()
        assert manager.publish_model().status == "completed"
        with read_release_files(manager._release_bucket, "v1") as group:
            assert group.files["x"].read_bytes() == b"model"
        assert not group.files["x"].exists()
    assert not path.exists()


def test_legacy_contracts_and_offline_import(config, tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from aigear.db.bucket import LocalGCSMock
    from aigear.management.asset_errors import SnapshotConflict
    from aigear.management.local_migration import migrate_local_assets
    from aigear.management.manifest import WorkspaceManifest, ReleaseManifest, SnapshotManifest

    samples = json.loads(Path(__file__).with_name("legacy_assets.json").read_text())
    classes = dict(workspace=WorkspaceManifest, release=ReleaseManifest, snapshot=SnapshotManifest)
    old = LocalGCSMock(None, tmp_path / "asset/buckets/train")
    for key, sample in samples.items():
        if sample["manifest_type"] == "workspace":
            from aigear.management.asset_errors import IntegrityError
            with pytest.raises(IntegrityError):
                WorkspaceManifest.from_json(json.dumps(sample))
            if key == "pending":
                continue
            # Exercise the separate offline storage transaction with a fresh idle V2 fixture.
            sample = WorkspaceManifest(pipeline_version="v1", revision=0, updated_at=sample["updated_at"],
                                       steps=sample["steps"]).model_dump(mode="json")
        parsed = classes[sample["manifest_type"]].from_json(json.dumps(sample))
        assert json.loads(parsed.model_dump_json(exclude_unset=True)) == sample
        if key == "pending" or sample["manifest_type"] == "release":
            continue
        for obj in parsed.committed_files():
            name = key.rsplit("/", 1)[0] + "/" + obj.path
            from aigear.db.storage_common import crc32c
            value = next(v for v in (b"\x01", b"\x02") if crc32c(v) == obj.crc32c)
            meta = old.write_bytes(name, value)
            assert meta.crc32c == obj.crc32c
            with old._connect() as db:
                db.execute("UPDATE objects SET generation=? WHERE name=?", (obj.generation, name))
        old.write_json(key, sample)
    from aigear.db.local_bucket import _Transaction
    install = _Transaction.install

    def interrupt(tx, *args):
        install(tx, *args)
        raise OSError("interrupted migration")

    with monkeypatch.context() as patch:
        patch.setattr(_Transaction, "install", interrupt)
        with pytest.warns(UserWarning), pytest.raises(OSError, match="interrupted migration"):
            migrate_local_assets("train", "v1")
    assert migrate_local_assets("train", "v1") == 2
    assets = AssetManager.from_config("v1", asset_type_enum=Custom)
    with pytest.raises(SnapshotConflict, match="Missing reference state"):
        assets.list()
    assert assets.switch("feature").download("nested/feature.bin").read_bytes() == b"\x02"
    assert not assets.switch("features").exists("nested/feature.bin")
    with pytest.raises(SnapshotConflict):
        migrate_local_assets("train", "v1")


def test_failed_registration_preserves_prior_backup(config, monkeypatch):
    manager = AssetManager.from_config("v1")
    scope = manager.switch("metrics")
    for i in range(2):
        with workflow_step("v1", "score", config, training_step="score"):
            for name in ("a", "b"):
                scope.get_local_path(name).write_bytes(bytes([i]))
                scope.upload(name)
        if i == 0:
            first = manager.register_snapshot()
    copy = manager._bucket.copy_blob

    def fail_second(source, *args, **kwargs):
        if source.endswith("/b"):
            raise OSError("interrupted")
        return copy(source, *args, **kwargs)

    from aigear.management.asset_errors import OperationIncomplete
    with monkeypatch.context() as patch:
        patch.setattr(manager._bucket, "copy_blob", fail_second)
        with pytest.raises(OperationIncomplete):
            manager.register_snapshot()
    assert manager.list() == [first]
    assert len(list(manager._bucket.bucket_path.glob("assets/v1/*/metrics/a"))) == 1
    assert manager.register_snapshot().run_id != first.run_id


@pytest.mark.parametrize("failure", ["checksum", "interrupted", "replacement"])
def test_stream_failure_preserves_prior_file(config, monkeypatch, tmp_path, failure):
    from google.cloud import storage
    from aigear.common.schema.bucket_schema import StorageError

    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    client = AssetManager.from_config("v1")._bucket
    meta = client.write_bytes("data", b"original")
    target = tmp_path / "previous"
    target.write_bytes(b"previous")

    def download(blob, stream, **kwargs):
        assert kwargs["if_generation_match"] == int(meta.generation)
        stream.write(b"wrong" if failure == "checksum" else b"original")
        if failure == "interrupted":
            raise OSError("interrupted")
        if failure == "replacement":
            client.write_bytes("data", b"changed")

    monkeypatch.setattr(storage.Blob, "download_to_file", download)
    with pytest.raises((IntegrityError, StorageError)):
        client.download("data", target, generation=meta.generation)
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_custom_category_lifecycle_without_enum(config, monkeypatch):
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    plain = Assets("v1", bucket_name="train", bucket_on=True, project_id="project")
    for i in range(2):
        with AssetManager.from_config("v1", asset_type_enum=Custom) as manager:
            with workflow_step("v1", "arbitrary", config, training_step="arbitrary"):
                scope = manager.switch(Custom.OTHER)
                scope.get_local_path("x").write_bytes(bytes([i]))
                scope.upload("x")
        record = plain.register_snapshot()
        if not i:
            first = record.run_id
    assert len(plain.list()) == 2
    assert len(plain.retire(1).retired) == 1
    plain.restore(first)
    assert plain.restore(first, target="running").status == "completed"
    assert plain._bucket.read_bytes("running/v1/explanation/x") == bytes([0])


def test_query_permission_is_not_absence(config, monkeypatch):
    from google.api_core.exceptions import Forbidden
    from aigear.management.asset_errors import AssetPermissionError

    service = GCSService(monkeypatch)
    config.gcp.bucket.on = True
    scope = AssetManager.from_config("v1").switch("features")
    client = scope.manager._bucket

    def forbidden(*args, **kwargs):
        raise Forbidden("denied")

    monkeypatch.setattr(service.client, "_get_resource", forbidden)
    with pytest.raises(AssetPermissionError) as failure:
        scope.exists("x")
    assert isinstance(failure.value.__cause__, Forbidden)


@pytest.mark.parametrize("case", ["changed", "omitted", "replaced"])
def test_local_commit_fences(config, case):
    from aigear.management.asset_errors import OperationIncomplete
    scope = AssetManager.from_config("v1").switch("training")
    with pytest.raises(OperationIncomplete if case == "omitted" else IntegrityError):
        with workflow_step("v1", "fit", config):
            path = scope.get_local_path("model")
            path.write_bytes(b"one")
            scope.upload("model")
            if case == "changed":
                path.write_bytes(b"two")
            if case == "omitted":
                scope.get_local_path("extra").write_bytes(b"missing upload")
        if case == "replaced":
            path.write_bytes(b"external")
            with workflow_step("v1", "fit", config):
                pass
    if case == "replaced":
        assert path.read_bytes() == b"external"


@pytest.mark.parametrize("cloud", [False, True])
def test_group_read_and_missing_upload(config, monkeypatch, cloud):
    from aigear.management.asset_errors import ExecutionConflict, OperationIncomplete
    if cloud:
        GCSService(monkeypatch)
        config.gcp.bucket.on = True
    manager = AssetManager.from_config("v1")
    scope = manager.switch("features")
    with pytest.raises(OperationIncomplete):
        with workflow_step("v1", "fit", config):
            scope.get_local_path("a").write_bytes(b"not uploaded")
    with workflow_step("v1", "fit", config):
        for name in ("a", "b"):
            scope.get_local_path(name).write_bytes(b"ok")
            scope.upload(name)
    with manager.read_session():
        assert scope.download("a").read_bytes() == b"ok"
        with pytest.raises(ExecutionConflict):
            with workflow_step("v1", "fit", config):
                pytest.fail("writer entered during group read")
        assert scope.download("b").read_bytes() == b"ok"
    with workflow_step("v1", "other", config):
        pass


@pytest.mark.parametrize("operation", ["install", "delete"])
def test_process_exit_before_sqlite_commit(config, tmp_path, operation):
    import subprocess
    import sys
    from aigear.common.schema.bucket_schema import ObjectNotFound

    manager = AssetManager.from_config("v1")
    scope = manager.switch("training")
    with workflow_step("v1", "fit", config, training_step="fit"):
        scope.get_local_path("model").write_bytes(b"payload")
        scope.upload("model")
    script = """
import os, sys
from pathlib import Path
from aigear import AssetManager
from aigear.db.local_bucket import _Transaction

manager = AssetManager("v1", bucket_name="train", bucket_on=False)
if sys.argv[1] == "install":
    install = _Transaction.install
    def interrupted(self, *args):
        install(self, *args)
        os._exit(42)
    _Transaction.install = interrupted
    manager.register_snapshot()
else:
    client = manager._bucket
    name = "running/v1/training/model"
    unlink = Path.unlink
    def interrupted(self, *args, **kwargs):
        unlink(self, *args, **kwargs)
        if self.name == "model":
            os._exit(42)
    Path.unlink = interrupted
    client.delete(name, if_generation_match=client.get_metadata(name).generation)
"""
    import os
    from pathlib import Path
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src")
               + os.pathsep + os.environ.get("PYTHONPATH", ""))
    result = subprocess.run([sys.executable, "-c", script, operation], cwd=tmp_path, timeout=40, env=env)
    assert result.returncode == 42
    if operation == "install":
        assert manager.register_snapshot().committed
        assert len(manager.list()) == 1
    else:
        with pytest.raises(ObjectNotFound):
            manager._bucket.get_metadata("running/v1/training/model")
    assert not list(manager._bucket._state.glob("*.install"))
    assert not list(manager._bucket._state.glob("*.delete"))


def test_list_validates_each_producer_once(config, monkeypatch):
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    manager = AssetManager.from_config("v1")
    scope = manager.switch("checkpoint")
    with workflow_step("v1", "fit", config):
        for i in range(10):
            scope.get_local_path(str(i)).write_bytes(b"content")
            scope.upload(str(i))
    client = manager._bucket
    original = client.get_metadata
    calls = []

    def observe(key):
        if "/checkpoint/" in key:
            calls.append(key)
        return original(key)

    monkeypatch.setattr(client, "get_metadata", observe)
    assert len(scope.list_files()) == 10
    assert len(calls) == 10


@pytest.mark.parametrize("cloud", [False, True])
def test_multi_file_session_releases_one_token_even_on_error(config, monkeypatch, cloud):
    from aigear.common.asset_context import RunOwnership
    if cloud:
        GCSService(monkeypatch)
        config.gcp.bucket.on = True
    manager = AssetManager.from_config("v1")
    scope = manager.switch("training")
    with workflow_step("v1", "fit", config):
        scope.get_local_path("x").write_bytes(b"x")
        scope.upload("x")
    calls = []
    update = RunOwnership._update_reader

    def track(self, token, *, acquire):
        calls.append((token, acquire))
        return update(self, token, acquire=acquire)

    monkeypatch.setattr(RunOwnership, "_update_reader", track)
    with pytest.raises(ValueError, match="decode"):
        with manager.read_session(), manager.read_session():
            assert scope.list_files() == ["x"]
            assert scope.download("x").read_bytes() == b"x"
            assert len(calls) == 1
            raise ValueError("decode")
    assert calls == [(calls[0][0], True), (calls[0][0], False)]
    assert manager._ownership().read()[0].reader_tokens == []


@pytest.mark.parametrize("cloud", [False, True])
def test_cross_version_lineage_and_registration(config, monkeypatch, cloud):
    from aigear import AssetLocation
    from aigear.common.asset_runtime import run_local_pipeline
    if cloud:
        GCSService(monkeypatch)
        config.gcp.bucket.on = True
    with AssetManager.from_config("v1") as first, AssetManager.from_config("v2") as second:
        features = first.switch(AssetType.FEATURES)
        roots = []
        for data in (b"earlier", b"later"):
            with workflow_step("v1", "training", config):
                features.get_local_path("x").write_bytes(data)
                features.upload("x")
            roots.append(first.register_snapshot().asset_id)
        model = second.switch(AssetType.TRAINING)
        reader = second.switch(AssetType.FEATURES)
        def execute(step):
            if step == "training":
                options = dict(source=AssetLocation.ASSETS, version="v1")
                latest = reader.download("x", **options)
                other = reader.download("x", **options, asset_id=roots[0])
                assert latest.read_bytes() == b"later"
                assert other.read_bytes() == b"earlier"
                other.write_bytes(b"changed")
                assert reader.download("x", **options, asset_id=roots[0]).read_bytes() == b"earlier"
                assert second.download_snapshot(version="v1").asset_id == roots[1]
                model.get_local_path("model").write_bytes(b"result")
                model.upload("model")
            elif step == "register":
                assert second.register_snapshot().sealed
            else:
                assert model.download("model", source=AssetLocation.ASSETS).read_bytes() == b"result"
        run_local_pipeline("v2", config, ["training", "register", "evaluate"], execute)
        _, snap = second._snapshots()[0]
        assert [i.asset_id for i in snap.steps["training"].inputs] == roots[::-1]
        assert [o.path for o in snap.committed_files()] == ["training/model"]
        if cloud:
            assert not first.retire(1, dry_run=True).planned


def test_qualified_upstream_first_and_default_root(config, monkeypatch):
    from aigear import AssetLocation
    from aigear.management.asset_errors import InvalidArtifact
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    with AssetManager.from_config("v1") as first, AssetManager.from_config("v2") as second:
        roots = []
        for payload in (b"a", b"b"):
            with workflow_step("v1", "training", config):
                scope = first.switch("features")
                for path in ["x", "a-scaler"]:
                    scope.get_local_path(path).write_bytes(payload)
                    scope.upload(path)
            roots.append(first.register_snapshot().asset_id)
        with workflow_step("v2", "training", config):
            for run in roots:
                second.switch("features").download("x", source=AssetLocation.ASSETS, version="v1", asset_id=run)
            model = second.switch("training")
            model.get_local_path("z-model").write_bytes(b"model")
            model.upload("z-model")
        root = second.register_snapshot()
        with pytest.raises(InvalidArtifact):
            second.publish_model(extra_files=["features/a-scaler"], dry_run=True)
        options = dict(extra_files=[dict(path="features/a-scaler", version="v1", asset_id=roots[0])])
        plan = second.publish_model(**options, dry_run=True)
        assert plan.root.asset_id == root.asset_id and plan.root.version == "v2"
        assert plan.files[0].source.snapshot_id == roots[0]
        result = second.publish_model(**options, expected_plan_id=plan.plan_id)
        assert second.publish_model(**options).operation_id == result.operation_id
        with second.read_release_files() as group:
            assert group.manifest.root == plan.root
            assert group.files["a-scaler"].read_bytes() == b"a"
            assert group.files["z-model"].read_bytes() == b"model"


def test_shards_one_selection_and_holder(config, monkeypatch):
    from aigear import AssetLocation
    from aigear.management.lineage import reference
    from time import perf_counter
    from tracemalloc import start, get_traced_memory, stop
    config.gcp.bucket.on = True
    service = GCSService(monkeypatch)
    with AssetManager.from_config("v1") as manager:
        scope = manager.switch("training")
        with workflow_step("v1", "training", config):
            for index in range(100):
                scope.get_local_path(str(index)).write_bytes(bytes([index]))
                scope.upload(str(index))
        root = manager.register_snapshot()
        calls = []
        original = Assets._logical_snapshots
        def count(self):
            calls.append(self.pipeline_version)
            return original(self)
        monkeypatch.setattr(Assets, "_logical_snapshots", count)
        start()
        before = len(service.requests)
        begin = perf_counter()
        for index in range(100):
            assert scope.download(str(index), source=AssetLocation.ASSETS).read_bytes() == bytes([index])
            if not index:
                first = perf_counter() - begin
        _, peak = get_traced_memory()
        stop()
        print("shards", len(service.requests)-before, "first seconds", first, "peak", peak)
        assert calls == ["v1"]
        assert len(reference(manager._bucket, "v1", root.asset_id)["holders"]) == 1
    assert not reference(manager._bucket, "v1", root.asset_id)["holders"]


def test_ten_layers_retain_direct_edges_only(config, monkeypatch):
    from aigear import AssetLocation
    from aigear.management.lineage import reference
    config.gcp.bucket.on = True
    GCSService(monkeypatch)
    with AssetManager.from_config("v1") as assets:
        scope = assets.switch("training")
        sizes = []
        ids = []
        for i in range(10):
            with workflow_step("v1", "training", config):
                if i:
                    assert scope.download(str(i-1), source=AssetLocation.ASSETS).read_bytes() == bytes([i-1])
                scope.get_local_path(str(i)).write_bytes(bytes([i]))
                scope.upload(str(i))
            snap = assets.register_snapshot()
            ids.append(snap.asset_id)
            meta, fixed = next(row for row in assets._snapshots() if row[1].run_id == snap.asset_id)
            sizes.append(meta.size)
            assert len(fixed.steps["training"].inputs) == int(i > 0)
            assert sum(item.size for item in fixed.committed_files()) == 1
        assert [record["run_id"] for record in assets.lineage()] == ids
        assert not assets.retire(1, dry_run=True).planned
        assert max(sizes[1:]) < 2 * min(sizes[1:])
        assert "snapshot/v1/" + ids[1] in reference(assets._bucket, "v1", ids[0])["holders"]
        print("manifest sizes", sizes)


@pytest.mark.parametrize("cloud", [False, True])
def test_inline_training_release(config, monkeypatch, cloud):
    from aigear.management.asset_errors import ExecutionConflict, InvalidArtifact

    if cloud:
        GCSService(monkeypatch)
    config.gcp.bucket.on = cloud
    with AssetManager.from_config("v1") as manager:
        with workflow_step("v1", "training", config):
            for category, name in [("features", "scaler"), ("training", "model")]:
                scope = manager.switch(category)
                scope.get_local_path(name).write_bytes(name.encode())
                scope.upload(name)
            if cloud:
                with pytest.raises(InvalidArtifact):
                    manager.publish_model()
            snapshot = manager.register_snapshot()
            with pytest.raises(ExecutionConflict):
                scope.get_local_path("late")
            assert snapshot.sealed and manager.register_snapshot() == snapshot
            manager.publish_model(extra_files=["features/scaler"])
        assert manager.register_snapshot() == snapshot
    with AssetManager.from_config("v1") as reader:
        from aigear.management.asset_errors import IntegrityError, MissingArtifact
        if cloud:
            monkeypatch.setenv("AIGEAR_RELEASE_ID", "different-release")
            with pytest.raises(IntegrityError, match="differs from deployment"):
                reader.release_files_path("model")
            monkeypatch.delenv("AIGEAR_RELEASE_ID")
        scaler, model = reader.release_files_path("features/scaler", "model")
        assert (scaler.read_bytes(), model.read_bytes()) == (b"scaler", b"model")
        assert reader.release_files_path("model", "scaler") == (model, scaler)
        assert reader.release_files_path(model.name) == model
        assert reader.release_files_path() == {"model": model, "scaler": scaler}
        with pytest.raises(MissingArtifact):
            reader.release_files_path("model", "absent")
        with pytest.raises(InvalidAssetPath):
            reader.release_files_path("../model")
        assert model.exists() and scaler.exists()
    assert not model.exists() and not scaler.exists()

    with pytest.raises(RuntimeError, match="decode"):
        with AssetManager.from_config("v1") as reader:
            temporary = reader.release_files_path("model")
            assert temporary.exists()
            raise RuntimeError("decode")
    assert not temporary.exists()


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize("mode", ["files", "directory"])
def test_manual_snapshot(config, tmp_path, monkeypatch, cloud, mode):
    if cloud:
        GCSService(monkeypatch)
    config.gcp.bucket.on = cloud
    root = tmp_path / "manual"
    paths = {"training/nested/model.pkl": root / "training/nested/model.pkl",
             "features/scaler.pkl": root / "features/scaler.pkl"}
    for key, source in paths.items():
        source.parent.mkdir(parents=True)
        source.write_bytes(key.encode())
    with AssetManager.from_config("v1") as manager:
        with workflow_step("v1", "training", config):
            scope = manager.switch("training")
            scope.get_local_path("other").write_bytes(b"pipeline")
            scope.upload("other")
            before = manager._ownership().read()
            options = {"files": paths} if mode == "files" else {"directory": root}
            snap = manager.register_snapshot(**options, description="manual", tags={"source": "manual"},
                                             metrics={"score": 0.95})
            assert manager._ownership().read() == before
        assert snap.sealed and snap.committed and manager.get(snap.asset_id) == snap
        assert set(snap.members) == set(paths)
        for source in paths.values():
            source.write_bytes(b"changed")
        result = manager.publish_model(asset_id=snap.asset_id, extra_files=["features/scaler.pkl"])
        assert result.status == ("completed" if cloud else "skipped")
        model, scaler = manager.release_files_path("model.pkl", "scaler.pkl")
        assert model.read_bytes() == b"training/nested/model.pkl"
        assert scaler.read_bytes() == b"features/scaler.pkl"


def test_manual_snapshot_validation_and_cleanup(config, tmp_path, monkeypatch):
    from aigear.management.asset_errors import InvalidArtifact
    source = tmp_path / "model.pkl"
    source.write_bytes(b"model")
    with AssetManager.from_config("v1") as manager:
        for options in (dict(files={}), dict(files={}, directory=tmp_path),
                        dict(files={"training/../x": source}), dict(directory=tmp_path / "missing"),
                        dict(files={"training/x": tmp_path}), dict(files={"training/x": tmp_path / "missing"})):
            with pytest.raises((ValueError, InvalidArtifact, InvalidAssetPath)):
                manager.register_snapshot(**options)
        bucket = manager._bucket
        upload = bucket.upload

        def interrupt(path, target, **kwargs):
            if target.endswith("/b"):
                raise OSError("interrupted")
            return upload(path, target, **kwargs)

        monkeypatch.setattr(bucket, "upload", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            manager.register_snapshot(files={"training/a": source, "training/b": source})
        assert not manager.list()
        assert not list(bucket.list_metadata("assets/v1/"))
        assert source.read_bytes() == b"model"


def test_manual_snapshot_lost_commit_response(config, tmp_path, monkeypatch):
    source = tmp_path / "weights"
    source.write_bytes(b"manual")
    with AssetManager.from_config("v1") as manager:
        bucket = manager._bucket
        write = bucket.write_json

        def lost_response(key, *args, **kwargs):
            meta = write(key, *args, **kwargs)
            if key.endswith("/manifest.json"):
                raise OSError("lost response")
            return meta

        monkeypatch.setattr(bucket, "write_json", lost_response)
        snapshot = manager.register_snapshot(files={"training/model.pkl": source}, description="manual")
        assert manager.list() == [snapshot]
        assert manager.release_files_path("model.pkl").read_bytes() == b"manual"


@pytest.mark.parametrize("phase", ["upload", "sidecars", "ready", "committed"])
def test_manual_process_exit_recovery(config, tmp_path, phase):
    import subprocess
    import sys

    source = tmp_path / "model.pkl"
    source.write_bytes(b"original")
    script = """
import os, sys
from aigear import AssetManager
manager = AssetManager("v1", bucket_name="train", bucket_on=False)
bucket = manager._bucket
phase = sys.argv[1]
write, upload = bucket.write_json, bucket.upload

def interrupt(key, value, **kwargs):
    if phase == "sidecars" and value.get("ready"):
        os._exit(42)
    if phase == "ready" and key.endswith("/manifest.json"):
        os._exit(42)
    result = write(key, value, **kwargs)
    if phase == "committed" and key.endswith("/manifest.json"):
        os._exit(42)
    return result

def partial(*args, **kwargs):
    result = upload(*args, **kwargs)
    if phase == "upload":
        os._exit(42)
    return result

bucket.write_json, bucket.upload = interrupt, partial
manager.register_snapshot(files={"training/model.pkl": "model.pkl"}, description="manual")
"""
    result = subprocess.run([sys.executable, "-c", script, phase], cwd=tmp_path, timeout=40)
    assert result.returncode == 42
    with AssetManager.from_config("v1") as manager:
        if phase in ("upload", "sidecars"):
            assert not manager.list()
            if phase == "upload":
                manager.register_snapshot(files={"training/new": source})
                assert len(manager.list()) == 1
            else:
                assert list(manager.recover_manual_snapshots().values()) == ["cleaned"]
                assert not manager._bucket.list_metadata("runtime/registrations/")
                assert not manager._bucket.list_metadata("runtime/references/")
            assert not any(m.name.endswith("/model.pkl") for m in manager._bucket.list_metadata("assets/"))
        else:
            assert list(manager.recover_manual_snapshots().values()) == ["committed"]
            assert manager.list()[0].description == "manual"
            assert manager.release_files_path("model.pkl").read_bytes() == b"original"
        assert manager.recover_manual_snapshots() == {}
    assert source.read_bytes() == b"original"


@pytest.mark.parametrize("cloud", [False, True])
def test_manual_active_and_interrupted_cleanup(config, monkeypatch, tmp_path, cloud):
    if cloud:
        GCSService(monkeypatch)
    config.gcp.bucket.on = cloud
    source = tmp_path / "input"
    source.write_bytes(b"data")
    with AssetManager.from_config("v1") as manager:
        bucket = manager._bucket
        upload = bucket.upload
        delete = bucket.delete

        def crash(*args, **kwargs):
            upload(*args, **kwargs)
            raise KeyboardInterrupt

        def interrupted_delete(*args, **kwargs):
            delete(*args, **kwargs)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(bucket, "upload", crash)
            with pytest.raises(KeyboardInterrupt):
                manager.register_snapshot(files={"training/model": source})
        assert list(manager.recover_manual_snapshots().values()) == ["active_or_unknown"]
        assert list(manager.recover_manual_snapshots(confirm_stopped=lambda *_: True).values()) == ["active_or_unknown"]
        monkeypatch.setattr("aigear.management.pipeline_runtime.process_stopped", lambda executor: True)
        with monkeypatch.context() as patch:
            patch.setattr(bucket, "delete", interrupted_delete)
            with pytest.raises(KeyboardInterrupt):
                manager.recover_manual_snapshots()
        assert list(manager.recover_manual_snapshots().values()) == ["cleaned"]
        assert manager.recover_manual_snapshots() == {}

def test_manual_conflicting_object_is_preserved(config, monkeypatch, tmp_path):
    source = tmp_path / "data"
    source.write_bytes(b"input")
    with AssetManager.from_config("v1") as manager:
        bucket = manager._bucket
        upload = bucket.upload

        def crash(*args, **kwargs):
            upload(*args, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(bucket, "upload", crash)
        with pytest.raises(KeyboardInterrupt):
            manager.register_snapshot(files={"training/model": source})
        member, = bucket.list_metadata("assets/v1/")
        bucket.write_bytes(member.name, b"replacement", if_generation_match=member.generation)
        monkeypatch.setattr("aigear.management.pipeline_runtime.process_stopped", lambda executor: None)
        assert list(manager.recover_manual_snapshots().values()) == ["active_or_unknown"]
        with pytest.raises(IntegrityError, match="ownership"):
            manager.recover_manual_snapshots(confirm_stopped=lambda *_: True)
        assert bucket.read_bytes(member.name) == b"replacement"
        assert bucket.list_metadata("runtime/manual-imports/")


@pytest.mark.parametrize("interrupted", [False, True])
def test_single_training_replay_preserves_default_across_new_snapshot(config, monkeypatch, interrupted):
    from aigear import AssetLocation, PipelineRuntime
    from aigear.management.pipeline_runtime import acquire_local
    from aigear.management.lineage import reference
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    with AssetManager.from_config("v1") as first, AssetManager.from_config("v2") as second:
        def publish_source(data):
            with workflow_step("v1", "training", config):
                scope = first.switch("features")
                scope.get_local_path("x").write_bytes(data)
                scope.upload("x")
            return first.register_snapshot().asset_id
        old = publish_source(b"original")
        owner = second._ownership()
        versions = dict(code_revision="a" * 40, input_version="data-1", config_digest="b" * 64)
        run = acquire_local(owner, ["training"], ["fetch", "training"], "single", "fixed",
                            versions=versions, replayable_steps=["training"])
        e = owner.prepare_step(run.run_id, run.owner_token, "training")
        def read():
            return second.switch("features").download("x", source=AssetLocation.ASSETS, version="v1").read_bytes()
        with owner.claim(run.run_id, run.owner_token, "training", e.step_attempt_token):
            if interrupted:
                with monkeypatch.context() as patch:
                    def unavailable(*args, **kwargs):
                        raise OSError("download interrupted")
                    patch.setattr(second._bucket, "download", unavailable)
                    with pytest.raises(OSError):
                        read()
                assert not owner.read()[0].pending_step.inputs
            else:
                assert read() == b"original"
            assert owner.read()[0].execution.retry_defaults == {"v1": old}
        newer = publish_source(b"replacement")
        assert newer != old
        monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
        calls = []
        def execute(step):
            calls.append(step)
            assert reference(second._bucket, "v1", old)["holders"]
            assert read() == b"original"
            model = second.switch("training")
            model.get_local_path("model").write_bytes(b"result")
            model.upload("model")
            assert second.register_snapshot().sealed
        runtime = PipelineRuntime("v2", config)
        token = runtime.resume(run.run_id, fingerprint="fixed", execute=execute)["plan_id"]
        runtime.resume(run.run_id, fingerprint="fixed", execute=execute, plan_id=token)
        assert calls == ["training"]
        assert runtime.status()["committed_steps"] == ["training"]
        assert second._snapshots()[0][1].steps["training"].inputs[0].asset_id == old
        holders = reference(second._bucket, "v1", old)["holders"]
        assert holders and all(not h.startswith("attempt/") for h in holders)
        assert not first.retire(1, dry_run=True).planned


@pytest.mark.parametrize("lost", [False, True])
def test_reference_interruption_node_preserves_python_registration(config, monkeypatch, lost):
    import json
    import subprocess
    from pathlib import Path
    from aigear import AssetLocation, PipelineRuntime
    from aigear.management import lineage
    from aigear.management.asset_errors import OperationIncomplete
    GCSService(monkeypatch)
    config.gcp.bucket.on = True
    with AssetManager.from_config("v1") as source, AssetManager.from_config("v2") as target:
        with workflow_step("v1", "training", config):
            features = source.switch("features")
            features.get_local_path("x").write_bytes(b"original")
            features.upload("x")
        old = source.register_snapshot().asset_id
        protect = lineage.protect
        def interrupt(bucket, steps, holder, **kwargs):
            if lost:
                protect(bucket, steps, holder, **kwargs)
            raise OSError("protect")
        with pytest.raises(OperationIncomplete):
            with workflow_step("v2", "training", config):
                assert target.switch("features").download("x", source=AssetLocation.ASSETS, version="v1").read_bytes() == b"original"
                model = target.switch("training")
                model.get_local_path("model").write_bytes(b"result")
                model.upload("model")
                with monkeypatch.context() as patch:
                    patch.setattr(lineage, "protect", interrupt)
                    target.register_snapshot()
        owner = target._ownership()
        before, generation = owner.read()
        run = before.execution.run_id
        operation = before.pending_operation
        assert operation.source.manifest.steps["training"].inputs[0].asset_id == old
        bridge = Path(__file__).resolve().parents[1] / "infrastructure/gcp/snapshot_protocol_bridge.mjs"
        request = dict(manifest=before.model_dump(mode="json"), objects={}, requiresPython=True)
        result = json.loads(subprocess.run(["node", str(bridge)], input=json.dumps(request).encode(),
                                           capture_output=True, check=True, timeout=20).stdout)
        assert result["interrupted"] and result["copies"] == 0 and result["generation"] == "1"
        assert result["manifest"] == request["manifest"]
        assert owner.read() == (before, generation)
        assert not target.list()
        monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
        runtime = PipelineRuntime("v2", config)
        preview = runtime.recover(run)
        assert preview["pending_operation_id"] == operation.operation_id
        assert runtime.recover(run, plan_id=preview["plan_id"])["status"] == "failed"
        assert not owner.read()[0].pending_operation
        assert target.get(run).sealed
        assert len(target.list()) == 1
        assert f"snapshot/v2/{run}" in lineage.reference(target._bucket, "v1", old)["holders"]
        assert not owner.read()[0].execution.committed_steps
