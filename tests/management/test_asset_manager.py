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
    for op in (manager.publish, manager.rollback_release, lambda: manager.restore("r"), lambda: manager.retire(1)):
        result = op()
        assert result.status is AssetActionStatus.SKIPPED and result.reason == "local_mode"
        assert result.release_uri is None
    with pytest.raises(ValueError):
        manager.publish(extra_files=["training/../x"])
    assert not list(tmp_path.iterdir())


def test_local_space_and_provenance(config, tmp_path):
    manager = AssetManager.from_config("v1", asset_type_enum=Custom)
    scopes = [manager.switch(k) for k in Custom]
    assert scopes[0].bucket_client is scopes[1].bucket_client
    for i in range(10):
        with workflow_step("v1", "transform", config):
            for j, scope in enumerate(scopes):
                path = scope.get_local_path("nested/x")
                path.write_bytes(bytes([i, j]))
                assert scope.upload("nested/x") == str(path)
                assert not scope.exists("nested/x")
        if i in (0, 9):
            snap = manager.register()
            assert snap == manager.register()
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
        with workflow_step("v1", "fit", config):
            path = scope.get_local_path("x")
            path.write_bytes(b"model")
            assert scope.upload("x") == "gs://train/running/v1/training/x"
        assert not path.exists()
        client = scope.bucket_client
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
        assert manager.publish_to_release_bucket().status == "completed"
        with read_release_files(manager._release_bucket, "v1") as group:
            assert group.files["x"].read_bytes() == b"model"
        assert not group.files["x"].exists()
    assert not path.exists()


def test_legacy_contracts_and_offline_import(config, tmp_path):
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
        parsed = classes[sample["manifest_type"]].from_json(json.dumps(sample))
        assert json.loads(parsed.to_json()) == sample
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
    with pytest.warns(UserWarning):
        assert migrate_local_assets("train", "v1") == 2
        assets = AssetManager.from_config("v1", asset_type_enum=Custom)
        assert len(assets.list()) == 2
        assert assets.switch("feature").download("nested/feature.bin").read_bytes() == b"\x02"
        assert not assets.switch("features").exists("nested/feature.bin")
        with pytest.raises(SnapshotConflict):
            migrate_local_assets("train", "v1")


def test_failed_registration_preserves_prior_backup(config, monkeypatch):
    manager = AssetManager.from_config("v1")
    scope = manager.switch("metrics")
    for i in range(2):
        with workflow_step("v1", "score", config):
            for name in ("a", "b"):
                scope.get_local_path(name).write_bytes(bytes([i]))
                scope.upload(name)
        if i == 0:
            first = manager.register()
    copy = manager._bucket.copy_blob

    def fail_second(source, *args, **kwargs):
        if source.endswith("/b"):
            raise OSError("interrupted")
        return copy(source, *args, **kwargs)

    from aigear.management.asset_errors import OperationIncomplete
    with monkeypatch.context() as patch:
        patch.setattr(manager._bucket, "copy_blob", fail_second)
        with pytest.raises(OperationIncomplete):
            manager.register()
    assert manager.list() == [first]
    assert len(list(manager._bucket.bucket_path.glob("assets/v1/*/metrics/a"))) == 1
    assert manager.register().run_id != first.run_id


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
            with workflow_step("v1", "arbitrary", config):
                scope = manager.switch(Custom.OTHER)
                scope.get_local_path("x").write_bytes(bytes([i]))
                scope.upload("x")
        record = plain.register()
        if not i:
            first = record.run_id
    assert len(plain.list()) == 2
    assert len(plain.retire(1).retired) == 1
    assert plain.restore(first, target="running").status == "completed"
    assert plain._bucket.read_bytes("running/v1/explanation/x") == bytes([0])


def test_query_permission_is_not_absence(config, monkeypatch):
    from google.api_core.exceptions import Forbidden
    from aigear.management.asset_errors import AssetPermissionError

    service = GCSService(monkeypatch)
    config.gcp.bucket.on = True
    scope = AssetManager.from_config("v1").switch("features")
    client = scope.bucket_client

    def forbidden(*args, **kwargs):
        raise Forbidden("denied")

    monkeypatch.setattr(service.client, "_get_resource", forbidden)
    with pytest.raises(AssetPermissionError) as failure:
        scope.exists("x")
    assert isinstance(failure.value.__cause__, Forbidden)
