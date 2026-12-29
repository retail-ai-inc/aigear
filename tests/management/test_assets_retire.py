from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from aigear import Assets
from aigear.common.asset_context import RunOwnership
from aigear.common.asset_runtime import workflow_step
from aigear.common.schema.bucket_schema import ObjectNotFound
from aigear.management.asset import AssetManagement
from aigear.management.asset_errors import InvalidArtifact, OperationIncomplete, SnapshotConflict
from aigear.management.asset_paths import snapshot_prefix


@pytest.fixture
def project(tmp_path, monkeypatch):
    from tests.gcs_service import GCSService
    GCSService(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id='project', logging=False,
        bucket=SimpleNamespace(on=True, train_bucket=SimpleNamespace(bucket_name='train'))))
    manager = AssetManagement('v1', 'feature', project_id='project', bucket_name='train', bucket_on=True)
    assets = Assets('v1', project_id='project', bucket_name='train', bucket_on=True)
    snapshots = []
    for count in range(3):
        with workflow_step('v1', 'features', config, training_step='features'):
            for name in ['x', 'y']:
                manager.get_local_path(name).write_bytes(f'features-{count}-{name}'.encode())
                manager.upload(name)
        snapshots.append(assets.register_snapshot())
    return assets, snapshots, config, manager


def test_retire_moves_only_older_groups_and_starts_custom_time_together(project):
    assets, snapshots, _, _ = project
    before = {value.run_id: value for value in snapshots}
    result = assets.retire(1)
    assert [item.run_id for item in result.retained] == [snapshots[-1].run_id]
    assert {item.run_id for item in result.retired} == {snapshots[0].run_id, snapshots[1].run_id}
    assert len(assets.list()) == 1 and len(assets.list(include_trash=True)) == 3
    for meta, snapshot in assets._snapshots(('trash',)):
        assert snapshot.registered_at == before[snapshot.run_id].registered_at
        assert snapshot.retired_at is not None and meta.custom_time == snapshot.retired_at
        prefix = meta.name.rsplit('/', 1)[0]
        for member in snapshot.committed_files():
            assert assets._bucket.get_metadata(f'{prefix}/{member.path}').custom_time == snapshot.retired_at
        source = snapshot_prefix('assets', 'v1', snapshot.run_id, snapshot.run_started_at)
        assert assets._bucket.list_metadata(source + '/') == []
    assert assets.retire(1).retired == []


@pytest.mark.parametrize('count', [True, False, 0, -1, 1.5, '2', None])
def test_retention_count_is_strict_and_checked_before_io(tmp_path, monkeypatch, count):
    monkeypatch.chdir(tmp_path)
    assets = Assets('v1', bucket_name='train', bucket_on=False)
    with pytest.raises(ValueError):
        assets.retire(count)
    assert not (tmp_path / 'asset').exists()


def test_empty_dry_run_does_not_create_bucket_or_cache(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assets = Assets('v1', bucket_name='train', bucket_on=False)
    assert assets.retire(1, dry_run=True).planned == []
    assert assets.list() == []
    assert not (tmp_path / 'asset').exists()


def test_dry_run_is_zero_write_and_stable_sort_uses_run_id_on_ties(project, monkeypatch):
    assets, snapshots, _, _ = project
    first_time = snapshots[0].registered_at
    for meta, snapshot in assets._snapshots():
        snapshot.sealed_at = first_time
        assets._bucket.write_json(meta.name, snapshot.model_dump(mode='json'), if_generation_match=meta.generation)
    def no_write(*args, **kwargs):
        raise AssertionError('dry-run attempted a mutation')
    for method in ['write_bytes', 'copy_blob', 'delete', 'update_metadata']:
        monkeypatch.setattr(assets._bucket, method, no_write)
    result = assets.retire(1, dry_run=True)
    ordered = sorted((value.run_id for value in snapshots), reverse=True)
    assert [item.run_id for item in result.retained] == ordered[:1]
    assert [item.run_id for item in result.planned] == ordered[1:]
    assert result.retired == []


def test_active_run_is_protected_and_can_exceed_keep_count(project):
    assets, snapshots, _, manager = project
    ownership = RunOwnership(manager.bucket_client, 'v1')
    workspace, generation = ownership.read()
    old_meta, old = next((m, s) for m, s in assets._snapshots() if s.run_id == snapshots[0].run_id)
    # Reproduce an old registered checkpoint still owned by a cloud run.
    workspace.execution.run_id = old.run_id
    workspace.execution.status = 'waiting'
    workspace.execution.terminal_status = None
    ownership._write(workspace, generation, 'test-active')
    result = assets.retire(1, dry_run=True)
    assert {item.run_id for item in result.retained} == {snapshots[-1].run_id, old.run_id}
    assert any(item.reason == 'workspace occupied' for item in result.incomplete)


@pytest.mark.parametrize('stage', ['source_mark', 'target_prepare', 'copy', 'target_commit', 'file_delete',
                                  'source_delete', 'custom_time', 'target_final'])
@pytest.mark.parametrize('after', [False, True])
def test_every_transfer_stage_can_resume_without_losing_group(project, monkeypatch, stage, after):
    assets, snapshots, _, _ = project
    # Keep two so exactly the oldest group is moved in this operation.
    bucket = assets._bucket
    methods = {name: getattr(bucket, name) for name in ['write_bytes', 'copy_blob', 'delete', 'update_metadata']}
    triggered = False
    def inject(name, args, kwargs):
        nonlocal triggered
        if triggered:
            return False
        key = str(args[0])
        match = False
        if name == 'write_bytes' and key.endswith('/manifest.json') and not key.startswith('running/'):
            value = json.loads(args[1])
            match = ((stage == 'source_mark' and key.startswith('assets/') and value.get('pending_operation'))
                or (stage == 'target_prepare' and key.startswith('trash/') and not value['committed'])
                or (stage == 'target_commit' and key.startswith('trash/') and value['committed'] and value.get('pending_operation'))
                or (stage == 'target_final' and key.startswith('trash/') and value['committed'] and not value.get('pending_operation')))
        elif stage == 'copy' and name == 'copy_blob': match = True
        elif stage == 'file_delete' and name == 'delete' and not key.endswith('/manifest.json'): match = True
        elif stage == 'source_delete' and name == 'delete' and key.endswith('/manifest.json'): match = True
        elif stage == 'custom_time' and name == 'update_metadata': match = True
        if match:
            triggered = True
        return bool(match)
    def wrap(name):
        def call(*args, **kwargs):
            fail = inject(name, args, kwargs)
            if fail and not after: raise OSError('interrupted before ' + stage)
            value = methods[name](*args, **kwargs)
            if fail: raise OSError('response lost after ' + stage)
            return value
        return call
    for name in methods:
        monkeypatch.setattr(bucket, name, wrap(name))
    with pytest.raises(OperationIncomplete) as failure:
        assets.retire(2)
    assert triggered and failure.value.operation_id and failure.value.partial_result.incomplete
    # Queries merge both locations and never expose the preparing copy as a second group.
    assert len(assets.list(include_trash=True)) == 3
    result = assets.retire(2)
    assert len(result.retired) == 1
    assert len(assets.list()) == 2
    moved = next(x for x in assets.list(include_trash=True) if x.run_id == snapshots[0].run_id)
    assert moved.location == 'trash'
    assert assets._ownership().read()[0].pending_operation is None


def test_external_source_version_is_never_deleted_after_target_commit(project, monkeypatch):
    assets, snapshots, _, _ = project
    bucket = assets._bucket
    original = bucket.delete
    modified = None
    def external_then_delete(key, **kwargs):
        nonlocal modified
        if not key.endswith('/manifest.json') and modified is None:
            modified = key
            bucket.write_bytes(key, b'external')
        return original(key, **kwargs)
    monkeypatch.setattr(bucket, 'delete', external_then_delete)
    with pytest.raises(OperationIncomplete):
        assets.retire(2)
    assert bucket.read_bytes(modified) == b'external'
    assert next(x for x in assets.list(include_trash=True) if x.run_id == snapshots[0].run_id).location == 'trash'
    assert len(assets.list(include_trash=True)) == 3


def test_external_source_manifest_change_stops_before_deleting_members(project, monkeypatch):
    assets, _, _, _ = project
    original = assets._persist_operation
    changed = False
    def change_manifest(operation):
        nonlocal changed
        original(operation)
        if operation.phase == 'cleaning' and not changed:
            changed = True
            key = operation.source.object.key
            assets._bucket.write_bytes(key, assets._bucket.read_bytes(key))
    monkeypatch.setattr(assets, '_persist_operation', change_manifest)
    with pytest.raises(OperationIncomplete):
        assets.retire(2)
    operation = assets._ownership().read()[0].pending_operation
    assert changed and all(not value.source_deleted for value in operation.progress)
    for value in operation.progress:
        assert assets._bucket.get_metadata(value.source.key).generation == value.source.generation


def test_custom_time_retry_uses_fixed_retired_at(project, monkeypatch):
    assets, snapshots, _, _ = project
    bucket = assets._bucket
    original = bucket.update_metadata
    once = False
    def interrupted(*args, **kwargs):
        nonlocal once
        value = original(*args, **kwargs)
        if not once:
            once = True
            raise OSError('patch response lost')
        return value
    monkeypatch.setattr(bucket, 'update_metadata', interrupted)
    with pytest.raises(OperationIncomplete):
        assets.retire(2)
    retired_at = assets._ownership().read()[0].pending_operation.retired_at
    bucket._clock = lambda: retired_at + timedelta(days=100)
    assets.retire(2)
    _, snapshot = next((meta, s) for meta, s in assets._snapshots(('trash',)) if s.run_id == snapshots[0].run_id)
    assert snapshot.retired_at == retired_at
    assert all(meta.custom_time == retired_at for meta in bucket.list_metadata(f'trash/v1/{snapshot.run_id}_'))


def test_partial_success_is_reported_when_later_group_fails(project, monkeypatch):
    assets, _, _, _ = project
    original = assets._bucket.copy_blob
    copies = 0
    def interrupted(*args, **kwargs):
        nonlocal copies
        copies += 1
        if copies == 3:
            raise OSError('second group failed')
        return original(*args, **kwargs)
    monkeypatch.setattr(assets._bucket, 'copy_blob', interrupted)
    with pytest.raises(OperationIncomplete) as failure:
        assets.retire(1)
    assert len(failure.value.partial_result.retired) == 1
    assert len(failure.value.partial_result.incomplete) == 1
    assert failure.value.cause is not None
    assert len(assets.retire(1).retired) == 1


def test_old_files_enter_trash_with_new_custom_time(project):
    assets, snapshots, _, _ = project
    old = datetime(2001, 1, 1, tzinfo=timezone.utc)
    meta, snapshot = next((meta, s) for meta, s in assets._snapshots() if s.run_id == snapshots[0].run_id)
    for member in snapshot.committed_files():
        info = assets._bucket.get_metadata(f'{meta.name.rsplit("/", 1)[0]}/{member.path}')
        assets._bucket.update_metadata(info.name, if_generation_match=info.generation,
            if_metageneration_match=info.metageneration, custom_time=old)
    started = datetime.now(timezone.utc)
    assets.retire(2)
    _, moved = next((meta, s) for meta, s in assets._snapshots(('trash',)))
    assert moved.retired_at >= started and moved.registered_at == snapshot.registered_at


def test_legacy_retention_none_skips_trash_listing_and_creation(project, monkeypatch):
    assets, _, _, _ = project
    assets._settings = SimpleNamespace(train_bucket=SimpleNamespace(trash_retention_days=None))
    original = assets._bucket.list_metadata
    def no_trash(prefix=''):
        assert not prefix.startswith('trash/')
        return original(prefix)
    monkeypatch.setattr(assets._bucket, 'list_metadata', no_trash)
    assert len(assets.list(include_trash=True)) == 3
    with pytest.raises(InvalidArtifact, match='disabled'):
        assets.retire(1)


def test_legacy_lifecycle_blocks_mutation_before_retirement_or_purge(project, monkeypatch):
    from aigear.infrastructure.gcp.bucket import trash_rule
    assets, snapshots, _, _ = project
    monkeypatch.setattr(assets._bucket, "get_lifecycle", lambda: SimpleNamespace(rules=[trash_rule(1)]))
    assert assets.retire(1, dry_run=True).planned
    with pytest.raises(SnapshotConflict, match="legacy"):
        assets.retire(1)
    with pytest.raises(SnapshotConflict, match="legacy"):
        assets.purge_trash(older_than_days=30, dry_run=False)
    assert len(assets.list()) == len(snapshots)
    assert assets._ownership().read()[0].pending_operation is None


def test_purge_after_manifest_delete_replays_fixed_cleanup(project, monkeypatch):
    from datetime import timedelta
    from aigear.management import purge
    assets, snapshots, _, _ = project
    old = snapshots[0].asset_id
    assets.retire(2)
    assert not assets.purge_trash(older_than_days=1)["planned"]
    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=31)
    monkeypatch.setattr(purge, "datetime", Future)
    assert assets.purge_trash(older_than_days=30)["planned"] == [old]
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs):
            raise OSError("interrupted after manifest deletion")
        patch.setattr(purge, "protect", interrupt)
        with pytest.raises(OSError):
            assets.purge_trash(older_than_days=30, dry_run=False)
    assert assets._snapshots(("trash",)) == []
    assert assets._ownership().read()[0].pending_operation.kind == "purge"
    assert assets.purge_trash(older_than_days=30, dry_run=False)["deleted"] == [old]
    assert assets._ownership().read()[0].pending_operation is None
    assert len(assets.list()) == 2


def test_reference_race_does_not_leave_pending_transfer(project, monkeypatch):
    from aigear.management.lineage import reference
    assets, snapshots, _, _ = project
    run = snapshots[0].asset_id
    begin = assets._begin_transfer
    def race(*args, **kwargs):
        op = begin(*args, **kwargs)
        reference(assets._bucket, "v1", run, add="reader/test")
        return op
    monkeypatch.setattr(assets, "_begin_transfer", race)
    with pytest.raises(OperationIncomplete):
        assets.retire(2)
    assert not assets._ownership().read()[0].pending_operation
    assert assets.get(run).sealed
    assert assets.retire(2, dry_run=True).retained[-1].holders == ["reader/test"]


def test_policy_precedence_and_reset(project):
    assets, _, config, _ = project
    assert assets.retire().reason == "retention_disabled"
    assets._settings = config.gcp.bucket
    train = assets._settings.train_bucket
    train.trash_retention_days, train.keep_latest = 30, 2
    assert len(assets.retire(dry_run=True).planned) == 1
    assets.set_keep_latest(1)
    assert len(assets.retire(dry_run=True).planned) == 2
    assert not assets.retire(3, dry_run=True).planned
    with pytest.raises(ValueError):
        assets.set_keep_latest(True)
    assert assets.retire(dry_run=True).keep_latest == 1
    assets.set_keep_latest(None)
    assert assets.retire(dry_run=True).keep_latest == train.keep_latest == 2
    assert len(assets.list()) == 3


def _train(assets, manager):
    manager.get_local_path("x").write_bytes(b"new")
    manager.upload("x")
    return assets.register_snapshot()


@pytest.mark.parametrize("configured,override,expected", [(None, None, 4), (2, None, 2), (3, 1, 1), (None, 2, 2)])
def test_retire_only_after_success(project, configured, override, expected):
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = configured
    with workflow_step("v1", "features", config, training_step="features"):
        assets.set_keep_latest(override)
        latest = _train(assets, manager)
        assert len(assets.list()) == 4
    assert len(assets.list()) == expected
    assert latest.run_id in {item.run_id for item in assets.list()}
    assert len(assets.list(include_trash=True)) == 4
    assert assets._ownership().read()[0].execution.status == "succeeded"
    assert assets.retire().reason == "retention_disabled"


def test_auto_retire_failure_is_nonfatal(project, monkeypatch, caplog):
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = 1
    def fail(*args):
        raise RuntimeError("injected maintenance failure")
    monkeypatch.setattr(Assets, "retire", fail)
    with workflow_step("v1", "features", config, training_step="features"):
        _train(assets, manager)
    assert "asset_auto_retire_failed" in caplog.text
    assert assets._ownership().read()[0].execution.status == "succeeded"
    assert len(assets.list()) == 4


def test_multistep_override_and_reset(project):
    from aigear.common.asset_runtime import run_local_pipeline
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = 2
    def execute(step):
        if step == "features":
            assets.set_keep_latest(1)
            _train(assets, manager)
        else:
            assert assets.retire(dry_run=True).keep_latest == 1
            assets.set_keep_latest(None)
            assert assets.retire(dry_run=True).keep_latest == 2
            assert len(assets.list()) == 4
    run_local_pipeline("v1", config, ["features", "finish"], execute, training_step="features")
    assert len(assets.list()) == 2


def test_failed_successor_never_retires(project):
    from aigear.common.asset_runtime import run_local_pipeline
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = 1
    def execute(step):
        if step == "features":
            _train(assets, manager)
        else:
            raise RuntimeError("failed successor")
    with pytest.raises(RuntimeError, match="failed successor"):
        run_local_pipeline("v1", config, ["features", "finish"], execute, training_step="features")
    assert len(assets.list()) == 4
    assert not assets._snapshots(("trash",))


def test_register_after_success_honors_run_override(project):
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = 3
    with workflow_step("v1", "features", config, training_step="features"):
        assets.set_keep_latest(1)
        manager.get_local_path("x").write_bytes(b"delayed")
        manager.upload("x")
    assert len(assets.list()) == 3
    latest = assets.register_snapshot(description="delayed")
    assert [s.run_id for s in assets.list()] == [latest.run_id]


def test_disabled_trash_never_schedules_retention(project):
    assets, _, config, manager = project
    config.gcp.bucket.train_bucket.trash_retention_days = None
    with workflow_step("v1", "features", config, training_step="features"):
        assets.set_keep_latest(1)
        _train(assets, manager)
    assert len(assets.list()) == 4
    assert "keep_latest" not in assets._ownership().read()[0].execution.model_dump()


def test_old_callback_cannot_retire_new_run(project):
    from aigear.management.retention import retire_after_success
    assets, _, config, manager = project
    old, _ = assets._ownership().read()
    with workflow_step("v1", "features", config, training_step="features"):
        _train(assets, manager)
    retire_after_success(assets._bucket, old, 1)
    assert len(assets.list()) == 4


def test_local_mode_never_creates_trash_from_policy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assets = Assets("v1", bucket_name="train", bucket_on=False)
    assets.set_keep_latest(1)
    assert assets.retire().reason == "local_mode"
    assert not (tmp_path / "asset").exists()


def test_automatic_retire_keeps_referenced_snapshots(project):
    from aigear.management.lineage import reference
    assets, snapshots, config, manager = project
    config.gcp.bucket.train_bucket.keep_latest = 1
    protected = snapshots[0].run_id
    reference(assets._bucket, "v1", protected, add="snapshot/v2/consumer")
    with workflow_step("v1", "features", config, training_step="features"):
        latest = _train(assets, manager)
    assert {item.run_id for item in assets.list()} == {latest.run_id, protected}
