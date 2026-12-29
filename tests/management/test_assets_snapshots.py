from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from aigear import Assets
from tests.runtime_plan import acquire_run
from aigear.common.asset_context import RunOwnership
from aigear.common.asset_runtime import workflow_step
from aigear.management.asset import AssetManagement
from aigear.management.asset_errors import (ExecutionConflict, InvalidArtifact, OperationIncomplete,
                                          SnapshotConflict, SnapshotNotFound)
from aigear.management.asset_paths import snapshot_prefix, manifest_key
from aigear.management.manifest import SnapshotManifest


@pytest.fixture
def project(tmp_path, monkeypatch):
    from tests.gcs_service import GCSService
    GCSService(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id='project', logging=False,
        bucket=SimpleNamespace(on=True, train_bucket=SimpleNamespace(bucket_name='train'))))
    manager = AssetManagement('v1', 'feature', project_id='project', bucket_name='train', bucket_on=True)
    assets = Assets('v1', project_id='project', bucket_name='train', bucket_on=True)
    return config, manager, assets


def produce(config, manager, name='features', file='x', data=b'data'):
    with workflow_step('v1', name, config, training_step=name):
        manager.get_local_path(file).write_bytes(data)
        manager.upload(file)


def test_construction_and_import_do_not_access_storage(tmp_path, monkeypatch):
    import aigear.management.assets as module
    def no_io(*args):
        raise AssertionError('constructor performed storage IO')
    monkeypatch.setattr(module, 'RealGCS', no_io)
    monkeypatch.setattr(module, 'LocalGCSMock', no_io)
    Assets('v1', bucket_name='train', bucket_on=False)
    Assets('v1', bucket_name='train', bucket_on=True)


def test_no_registration_creates_no_snapshot(project):
    config, manager, assets = project
    produce(config, manager)
    assert assets.list() == []


def test_register_last_completed_run_is_sealed_idempotent_and_read_only_queries(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    result = assets.register_snapshot()
    assert result.sealed and result.committed and result.included_steps == ['features']
    assert assets.register_snapshot() == result
    def no_write(*args, **kwargs):
        raise AssertionError('query mutated state')
    monkeypatch.setattr(assets._bucket, 'write_json', no_write)
    assert assets.list() == [result]
    assert assets.get(result.run_id) == result
    with pytest.raises(SnapshotNotFound):
        assets.get('unknown')


def test_cloud_run_registers_after_training_commit(project, monkeypatch):
    config, feature, assets = project
    model = AssetManagement('v1', 'training', project_id='project', bucket_name='train', bucket_on=True)
    ownership = RunOwnership(feature.bucket_client, 'v1')
    steps = ["preprocessing", "save_features", "training", "save_model"]
    run = acquire_run(ownership, 'cloud-run', datetime.now(timezone.utc), steps=steps)
    for name in steps:
        e = ownership.prepare_step(run.run_id, run.owner_token, name)
        for key, value in dict(AIGEAR_OWNER_TOKEN=e.owner_token, AIGEAR_STEP_ATTEMPT_TOKEN=e.step_attempt_token,
            AIGEAR_RUN_ID=e.run_id, AIGEAR_PIPELINE_VERSION='v1', AIGEAR_STEP_NAME=name, AIGEAR_TRAIN_BUCKET='train').items():
            monkeypatch.setenv(key, value)
        with workflow_step('v1', name, config, expected_steps=steps):
            if name == 'preprocessing':
                feature.get_local_path('x').write_bytes(b'features'); feature.upload('x')
            elif name == 'training':
                feature.download('x')
                model.get_local_path('model').write_bytes(b'model'); model.upload('model')
            elif name == "save_features":
                with pytest.raises(InvalidArtifact, match="committed training"):
                    assets.register_snapshot()
            else:
                registered = assets.register_snapshot()
                assert registered.sealed
    assert assets.list() == [registered]
    ownership.finalize(e.run_id, e.owner_token, e.current_step, e.step_attempt_token,
                       succeeded=True, seal=assets._seal_run)
    result = assets.register_snapshot()
    assert result == assets.get(run.run_id)
    assert result.sealed and len(assets.list()) == 1
    assert result.sources['training'].producer_run_id == run.run_id


def test_snapshot_validity_independent_of_current_workspace(project):
    config, manager, assets = project
    produce(config, manager)
    checkpoint = assets.register_snapshot()
    produce(config, manager, data=b'changed')
    assert assets.get(checkpoint.run_id).sealed
    _, snapshot = assets._snapshots()[0]
    from aigear.management.artifact_validity import valid_step
    prefix = snapshot_prefix('assets', 'v1', snapshot.run_id, snapshot.run_started_at)
    assert valid_step(snapshot, 'features', assets._bucket, prefix)


def test_pending_output_cannot_be_registered(project):
    config, manager, assets = project
    with workflow_step('v1', 'features', config):
        manager.get_local_path('x').write_bytes(b'data'); manager.upload('x')
        with pytest.raises(ExecutionConflict):
            assets.register_snapshot()
    assert assets.list() == []


def test_empty_stale_and_failed_workspace_rejects_registration(project):
    config, manager, assets = project
    with pytest.raises(SnapshotNotFound):
        assets.register_snapshot()
    with workflow_step('v1', 'management', config):
        pass
    with pytest.raises(InvalidArtifact):
        assets.register_snapshot()
    produce(config, manager)
    with pytest.raises(RuntimeError):
        with workflow_step('v1', 'features', config):
            raise RuntimeError('failed')
    with pytest.raises(InvalidArtifact):
        assets.register_snapshot()


def test_external_call_cannot_impersonate_waiting_run(project):
    config, manager, assets = project
    produce(config, manager)
    ownership = RunOwnership(manager.bucket_client, 'v1')
    acquire_run(ownership, 'another', datetime.now(timezone.utc))
    with pytest.raises(ExecutionConflict):
        assets.register_snapshot()


def test_successful_subset_cannot_be_registered(project):
    config, manager, assets = project
    with workflow_step('v1', 'features', config, expected_steps=['features', 'training']):
        manager.get_local_path('x').write_bytes(b'features')
        manager.upload('x')
    assert assets._ownership().read()[0].execution.status == 'succeeded'
    with pytest.raises(InvalidArtifact, match='complete successful'):
        assets.register_snapshot()
    assert assets.list() == []


def test_local_full_pipeline_registers_one_run(project):
    from aigear.common.asset_runtime import run_local_pipeline

    config, manager, assets = project

    def execute(step):
        if step == 'training':
            assert manager.download('features').read_bytes() == b'features'
        manager.get_local_path(step).write_bytes(step.encode())
        manager.upload(step)

    run_local_pipeline('v1', config, ['features', 'training'], execute)
    snapshot = assets.register_snapshot()
    assert snapshot.sealed
    assert set(snapshot.included_steps) == {'features', 'training'}
    assert {origin.producer_run_id for origin in snapshot.sources.values()} == {snapshot.run_id}


def test_timeout_after_copy_reuses_owned_remote_version(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    original = assets._bucket.copy_blob
    calls = []
    def timeout_once(*args, **kwargs):
        meta = original(*args, **kwargs)
        calls.append(meta)
        if len(calls) == 1:
            raise TimeoutError('response lost')
        return meta
    monkeypatch.setattr(assets._bucket, 'copy_blob', timeout_once)
    with pytest.raises(OperationIncomplete) as failure:
        assets.register_snapshot()
    assert failure.value.operation_id and failure.value.partial_result
    result = assets.register_snapshot()
    assert result.sealed and len(calls) == 1
    assert assets._ownership().read()[0].pending_operation is None


def test_interrupted_target_commit_is_reconciled_without_second_copy(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    original = assets._bucket.write_json
    def lost_response(key, value, **kwargs):
        result = original(key, value, **kwargs)
        if key.startswith('assets/') and value['committed']:
            raise TimeoutError('commit response lost')
        return result
    monkeypatch.setattr(assets._bucket, 'write_json', lost_response)
    with pytest.raises(OperationIncomplete):
        assets.register_snapshot()
    monkeypatch.setattr(assets._bucket, 'write_json', original)
    assert assets.register_snapshot().sealed


def test_interrupted_registration_preserves_source_and_blocks_new_run(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    monkeypatch.setattr(assets._bucket, 'copy_blob', lambda *a, **k: (_ for _ in ()).throw(OSError('interrupted')))
    with pytest.raises(OperationIncomplete):
        assets.register_snapshot()
    assert manager.bucket_client.read_bytes('running/v1/feature/x') == b'data'
    assert assets.list() == []
    with pytest.raises(ExecutionConflict):
        with workflow_step('v1', 'next', config):
            pass


def test_source_conflict_aborts_only_owned_candidates_and_releases_operation(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    original = assets._bucket.copy_blob
    def changed_source(*args, **kwargs):
        result = original(*args, **kwargs)
        manager.bucket_client.write_bytes('running/v1/feature/x', b'external')
        return result
    monkeypatch.setattr(assets._bucket, 'copy_blob', changed_source)
    with pytest.raises(SnapshotConflict):
        assets.register_snapshot()
    assert assets.list() == []
    assert assets._ownership().read()[0].pending_operation is None
    assert manager.bucket_client.read_bytes('running/v1/feature/x') == b'external'


@pytest.mark.parametrize('fault', [None, 'copy_after', 'commit_after'])
def test_python_pending_registration_can_be_finished_and_sealed_by_node(project, monkeypatch, fault):
    import base64
    import json
    from pathlib import Path
    import subprocess
    from aigear.management.manifest import WorkspaceManifest
    config, manager, assets = project
    produce(config, manager)
    original = assets._bucket.copy_blob
    monkeypatch.setattr(assets._bucket, 'copy_blob', lambda *a, **k: (_ for _ in ()).throw(OSError('interrupted')))
    with pytest.raises(OperationIncomplete):
        assets.register_snapshot()
    monkeypatch.setattr(assets._bucket, 'copy_blob', original)
    manifest = assets._ownership().read()[0]
    objects = {meta.name: dict(generation=meta.generation, metageneration=meta.metageneration, size=str(meta.size),
        crc32c=meta.crc32c, metadata=meta.metadata,
        body_b64=base64.b64encode(assets._bucket.read_bytes(meta.name, generation=meta.generation)).decode())
        for meta in assets._bucket.list_metadata()}
    bridge = Path(__file__).parents[1] / 'infrastructure/gcp/snapshot_protocol_bridge.mjs'
    result = subprocess.run(['node', str(bridge)], input=json.dumps(dict(manifest=manifest.model_dump(mode='json'), objects=objects, fault=fault)),
                            capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert WorkspaceManifest.model_validate(output['manifest']).pending_operation is None
    snapshots = [value for key, value in output['objects'].items() if key.startswith('assets/') and key.endswith('/manifest.json')]
    snapshot = SnapshotManifest.from_json(base64.b64decode(snapshots[0]['body_b64']))
    assert snapshot.sealed and snapshot.committed
    assert snapshot.registered_at == manifest.pending_operation.started_at
    assert output['copies'] == 1
    assert output['interrupted'] is bool(fault)

def test_step_cleans_own_outputs_before_user_code(project):
    config, manager, assets = project
    produce(config, manager, name='upstream', file='input', data=b'input')
    produce(config, manager, name='features', file='x', data=b'old')
    manager.bucket_client.write_bytes('running/v1/feature/unmanaged', b'keep')

    with pytest.raises(RuntimeError, match='step failed'):
        with workflow_step('v1', 'features', config):
            assert manager.bucket_client.list_metadata('running/v1/feature/x') == []
            assert manager.download('input').read_bytes() == b'input'
            assert manager.bucket_client.read_bytes('running/v1/feature/unmanaged') == b'keep'
            raise RuntimeError('step failed')

    with pytest.raises(InvalidArtifact, match='complete successful'):
        assets.register_snapshot()


def test_pending_registration_cannot_overwrite_newer_progress(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)

    def interrupted(*args, **kwargs):
        raise OSError('copy interrupted')

    monkeypatch.setattr(assets._bucket, 'copy_blob', interrupted)
    with pytest.raises(OperationIncomplete):
        assets.register_snapshot()
    stale = assets._ownership().read()[0].pending_operation
    current = stale.model_copy(deep=True)
    assets._persist_operation(current)
    with pytest.raises(ExecutionConflict, match='progress changed'):
        assets._persist_operation(stale)
    with pytest.raises(ExecutionConflict):
        assets._clear_operation(stale)
    assert assets._ownership().read()[0].pending_operation.progress_revision == current.progress_revision

def test_list_and_get_fail_closed_on_concurrent_workspace_generation_change(project, monkeypatch):
    config, manager, assets = project
    produce(config, manager)
    snapshot = assets.register_snapshot()
    read_bytes = assets._bucket.read_bytes
    ownership = RunOwnership(manager.bucket_client, 'v1')
    races = []

    def interleaved_read(key, **kwargs):
        if key == ownership.key:
            with ownership.external_read():
                pass
            races.append(key)
        return read_bytes(key, **kwargs)

    monkeypatch.setattr(assets._bucket, 'read_bytes', interleaved_read)
    with pytest.raises(ExecutionConflict):
        assets.list()
    with pytest.raises(ExecutionConflict):
        assets.get(snapshot.run_id)
    preview = assets.retire(1, dry_run=True)
    assert not preview.planned
    assert [item.reason for item in preview.incomplete] == ['workspace changed during retirement preview']
    assert races == [ownership.key, ownership.key, ownership.key]


@pytest.mark.parametrize("fault", ["copy", "metadata", "sealed"])
@pytest.mark.parametrize("inline", [False, True])
def test_active_registration_stopped_recovery(project, monkeypatch, fault, inline):
    from aigear.common.asset_runtime import run_local_pipeline
    config, manager, assets = project
    owner = assets._ownership()
    bucket_type = type(assets._bucket)
    method = "copy_blob" if fault == "copy" else "write_json"
    original = getattr(bucket_type, method)
    def interrupt(bucket, key, *args, **kwargs):
        if fault == "copy" or (fault == "metadata" and key.startswith("runtime/registrations/")):
            raise OSError("interrupted")
        result = original(bucket, key, *args, **kwargs)
        if fault == "sealed" and key.startswith("assets/") and key.endswith("manifest.json") and args[0]["sealed"]:
            raise OSError("lost response")
        return result

    def execute(name):
        if name == "training":
            manager.get_local_path("x").write_bytes(b"trained")
            manager.upload("x")
        if inline or name == "register":
            with monkeypatch.context() as patch:
                patch.setattr(bucket_type, method, interrupt)
                assets.register_snapshot(description="test")
    with pytest.raises(OperationIncomplete):
        run_local_pipeline("v1", config, ["training", "register"], execute)
    workspace, _ = owner.read()
    run = workspace.execution
    assert workspace.pending_step and workspace.pending_operation and not assets.list()
    # V2 replacement for recover_stopped: verify stop, rotate ownership, reject stale worker.
    from aigear.management.pipeline_runtime import PipelineRuntime
    runtime = PipelineRuntime("v1", config)
    with pytest.raises(OperationIncomplete):
        runtime.recover(run.run_id)
    monkeypatch.setattr("aigear.management.pipeline_runtime.stopped", lambda _: True)
    preview = runtime.recover(run.run_id)
    assert "resume" not in preview["allowed_actions"]
    assert runtime.recover(run.run_id, plan_id=preview["plan_id"])["status"] == "failed"
    recovered = owner.read()[0].execution
    assert recovered.terminal_status == "failed"
    assert recovered.owner_token != run.owner_token
    with pytest.raises(ExecutionConflict):
        owner.finalize(run.run_id, run.owner_token, run.current_step, run.step_attempt_token,
                       succeeded=False, seal=assets._seal_run)
    assert assets.get(run.run_id).description == "test"
    if inline:
        assert owner.read()[0].steps["training"].status == "failed"
    else:
        assert assets.register_snapshot() == assets.get(run.run_id)


@pytest.mark.parametrize("fingerprint", [None, "fixed"])
def test_requested_subset_custom_boundary_and_failed_later_task(tmp_path, monkeypatch, fingerprint):
    from aigear import AssetManager
    from aigear.common.asset_runtime import run_local_pipeline
    monkeypatch.chdir(tmp_path)
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id="project",
        bucket=SimpleNamespace(on=False, train_bucket=SimpleNamespace(bucket_name="train"))))
    with AssetManager("v1", project_id="project", bucket_name="train", bucket_on=False) as manager:
        def execute(name):
            if name == "fit":
                model = manager.switch("training")
                model.get_local_path("x").write_bytes(b"trained")
                model.upload("x")
                assert manager.register_snapshot().sealed
            elif name == "register":
                manager.register_snapshot()
            else:
                raise RuntimeError("evaluation failed")
        with pytest.raises(RuntimeError, match="evaluation failed"):
            run_local_pipeline("v1", config, ["fit", "register", "evaluation"], execute, training_step="fit",
                               expected_steps=["features", "fit", "register", "evaluation"], fingerprint=fingerprint)
        assert manager.list()[0].included_steps == ["fit"]
        with pytest.raises(InvalidArtifact):
            run_local_pipeline("v1", config, ["register"], execute, training_step="fit", fingerprint=fingerprint)


def test_registration_does_not_commit_failed_training_or_publish(project):
    config, feature, assets = project
    with pytest.raises(RuntimeError, match="post-registration"):
        with workflow_step("v1", "training", config):
            feature.get_local_path("x").write_bytes(b"trained")
            feature.upload("x")
            snapshot = assets.register_snapshot()
            assert snapshot.sealed
            assert not assets._ownership().read()[0].execution.committed_steps
            raise RuntimeError("post-registration")
    manifest, _ = assets._ownership().read()
    assert manifest.execution.status == "failed"
    assert manifest.execution.committed_steps == [] and not manifest.execution.delivery_operations
    assert assets.get(snapshot.run_id).sealed and len(assets.list()) == 1
    member = assets._snapshots()[0][0].name.rsplit("/", 1)[0] + "/feature/x"
    assert assets._bucket.read_bytes(member) == b"trained"
