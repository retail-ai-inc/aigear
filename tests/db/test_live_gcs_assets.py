"""Opt-in small-object contract against an explicitly configured test bucket."""
from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest

from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed
from aigear.db.bucket import RealGCS


@pytest.mark.live_gcs
@pytest.mark.skipif(not os.environ.get('AIGEAR_TEST_GCS_BUCKET'), reason='No authorized GCS test bucket configured')
def test_authorized_gcs_small_object_versions_copy_and_custom_time():
    bucket = RealGCS(os.environ.get('AIGEAR_TEST_GCS_PROJECT'), os.environ['AIGEAR_TEST_GCS_BUCKET'])
    operation = uuid4().hex
    prefix = 'aigear-contract-test/' + operation
    source, destination = prefix + '/source.json', prefix + '/copy.json'
    owned = {}
    try:
        info = bucket.write_bytes(source, b'{"value":1}', if_generation_match='0',
            custom_time=datetime.now(timezone.utc), metadata={'aigear_operation': operation}, content_type='application/json')
        owned[source] = info.generation
        assert bucket.read_json(source, generation=info.generation) == {'value': 1}
        with pytest.raises(PreconditionFailed): bucket.write_json(source, {'value': 2}, if_generation_match='0')
        copied = bucket.copy_blob(source, destination, source_generation=info.generation, if_generation_match='0',
            metadata={'aigear_operation': operation})
        owned[destination] = copied.generation
        assert copied.custom_time is None and copied.crc32c == info.crc32c and copied.size == info.size
        now = datetime.now(timezone.utc)
        updated = bucket.update_metadata(destination, if_generation_match=copied.generation,
            if_metageneration_match=copied.metageneration, custom_time=now)
        assert updated.generation == copied.generation and updated.custom_time == now
    finally:
        try:
            for key in [destination, source]:
                try:
                    info = bucket.get_metadata(key)
                except ObjectNotFound:
                    continue
                if info.metadata.get('aigear_operation') == operation and (key not in owned or owned[key] == info.generation):
                    bucket.delete(key, if_generation_match=info.generation)
        finally:
            bucket.close()


@pytest.mark.live_gcs
@pytest.mark.skipif(not os.environ.get("AIGEAR_LINEAGE_BUCKETS"), reason="Disposable lineage buckets required")
def test_isolated_lineage_release_and_restore(monkeypatch):
    from time import perf_counter
    from types import SimpleNamespace
    from tracemalloc import start, get_traced_memory, stop
    from collections import Counter
    from aigear import AssetManager, AssetLocation
    from aigear.common.asset_runtime import workflow_step
    from aigear.management.lineage import reference
    from aigear.management.asset_errors import SnapshotConflict, SnapshotNotFound
    from google.auth.transport.requests import AuthorizedSession

    train, release = os.environ["AIGEAR_LINEAGE_BUCKETS"].split(",")
    assert train != release and all(name.startswith("aigear-sklearn-") for name in [train, release])
    project = os.environ["AIGEAR_TEST_GCS_PROJECT"]
    opts = dict(project_id=project, bucket_name=train, release_bucket_name=release)
    cfg = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id=project, bucket=SimpleNamespace(
        on=True, train_bucket=SimpleNamespace(bucket_name=train))))
    prefix = "lineage-" + uuid4().hex[:10]
    one, two = prefix + "-one", prefix + "-two"
    requests = Counter()
    send = AuthorizedSession.request
    def measure(self, method, url, *args, **kwargs):
        result = send(self, method, url, *args, **kwargs)
        requests[method, result.status_code] += 1
        return result
    monkeypatch.setattr(AuthorizedSession, "request", measure)
    with AssetManager(one, **opts) as a, AssetManager(two, **opts) as b:
        def produce(manager, payload, *, parent=None):
            with workflow_step(manager.pipeline_version, "training", cfg):
                if parent:
                    previous = manager.switch("features").download("x", version=one, asset_id=parent,
                                                                  source=AssetLocation.ASSETS)
                    assert previous.read_bytes() == b"A"
                for category, name in ([("training", "model")] if parent else
                                       [("features", "x"), ("features", "a-scaler"), ("training", "model")]):
                    scope = manager.switch(category)
                    scope.get_local_path(name).write_bytes(payload)
                    scope.upload(name)
            result = manager.register()
            assert manager.register() == result
            print("snapshot", manager.pipeline_version, result.asset_id, result.members, flush=True)
            return result.asset_id

        first = produce(a, b"A")
        second = produce(a, b"B")
        start()
        before = sum(requests.values())
        begin = perf_counter()
        with AssetManager(one, **opts) as reader:
            assert reader.download_snapshot().asset_id == second
            elapsed = perf_counter() - begin
            for _ in range(100):
                assert reader.switch("features").download("x", source="assets").read_bytes() == b"B"
            assert len(reference(a._bucket, one, second)["holders"]) == 1
        peak = get_traced_memory()[1]
        stop()
        print("100 reads", sum(requests.values())-before, "latest_seconds", elapsed, "peak_bytes", peak, flush=True)
        root = produce(b, b"C", parent=first)
        assert not a.retire(1, dry_run=True).planned
        assert b.get(root).members == ("training/model",)
        choice = dict(asset_id=root, extra_files=["features/a-scaler"])
        plan = b.register_to_release_gcs(**choice, dry_run=True)
        assert plan.files[0].source.version == one and plan.root.version == two
        result = b.register_to_release_gcs(**choice, expected_plan_id=plan.plan_id)
        assert b.register_to_release_gcs(**choice).operation_id == result.operation_id
        with b.read_release_files() as group:
            assert group.files["model"].read_bytes() == b"C" and group.files["a-scaler"].read_bytes() == b"A"
        third = produce(a, b"D")
        plan_b = a.register_to_release_gcs(asset_id=second, dry_run=True)
        a.register_to_release_gcs(asset_id=third)
        # A failed execution pins its selected snapshot until the caller closes.
        with AssetManager(one, **opts) as caller, pytest.raises(SnapshotConflict):
            caller.register_to_release_gcs(asset_id=second, expected_plan_id=plan_b.plan_id)
        assert reference(a._bucket, one, second)["holders"] == []
        assert [item.run_id for item in a.retire(1).retired] == [second]
        with pytest.raises(SnapshotNotFound):
            a.restore(second, target="running")
        a.restore(second)
        before_restore = a.download_snapshot(asset_id=second)
        a.restore(second, target="running")
        assert a.download_snapshot(asset_id=second).generation == before_restore.generation
        assert a.switch("training").download("model").read_bytes() == b"B"
        print("plan_bytes", len(plan.model_dump_json().encode()), "manifest_bytes", b._snapshots()[0][0].size,
              "reference_bytes", a._bucket.get_metadata(f"runtime/references/{one}/{first}.json").size,
              "requests", requests, flush=True)
