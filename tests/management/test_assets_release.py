from types import SimpleNamespace
import json

import pytest

from aigear import AssetManager
from aigear.common.asset_context import RunOwnership
from aigear.common.asset_runtime import workflow_step
from aigear.common.schema.bucket_schema import ObjectNotFound
from aigear.management.asset import AssetManagement
from aigear.management.asset_errors import (BackupUnavailable, ExecutionConflict, InvalidArtifact,
                                          OperationIncomplete, SnapshotConflict)
from aigear.management.manifest import ReleaseManifest


@pytest.fixture
def project(tmp_path, monkeypatch):
    from tests.gcs_service import GCSService
    GCSService(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id='project', logging=False,
        bucket=SimpleNamespace(on=True, train_bucket=SimpleNamespace(bucket_name='train'))))
    model = AssetManagement('v1', 'training', project_id='project', bucket_name='train', bucket_on=True)
    feature = AssetManagement('v1', 'feature', project_id='project', bucket_name='train', bucket_on=True)
    assets = AssetManager('v1', project_id='project', bucket_name='train', bucket_on=True, release_bucket_name='release')
    return config, feature, model, assets


def produce(project, value):
    config, feature, model, assets = project
    with workflow_step('v1', 'features', config):
        feature.get_local_path('scaler.pkl').write_bytes(b'scaler-' + value); feature.upload('scaler.pkl')
    with workflow_step('v1', 'training', config):
        feature.download('scaler.pkl')
        model.get_local_path('model.pkl').write_bytes(b'model-' + value); model.upload('model.pkl')
    assets.register_snapshot()
    assets.close()


def manifest(assets, prefix='v1'):
    from aigear.management.release_plan import Delivery
    return Delivery.model_validate_json(assets._release_bucket.read_bytes(prefix + '/manifest.json'))


def test_publish_maps_training_and_extra_files_backup_and_rollback_preserve_origins(project):
    config, feature, model, assets = project
    produce(project, b'one')
    first = assets.publish_model(extra_files=['feature/scaler.pkl'])
    assert first.backup_uri is None
    assert {file.path for file in first.files} == {'model.pkl', 'scaler.pkl'}
    initial = manifest(assets)
    assert assets.publish_model(extra_files=['feature/scaler.pkl']).operation_id == first.operation_id
    produce(project, b'two')
    second = assets.publish_model(extra_files=['feature/scaler.pkl'])
    backup = manifest(assets, 'backup/v1')
    assert second.backup_uri and backup.committed
    assert {file.source_object.key for file in backup.files} == {file.source_object.key for file in initial.files}
    assert assets._release_bucket.read_bytes('backup/v1/model.pkl') == b'model-one'
    assert assets._release_bucket.read_bytes('backup/v1/scaler.pkl') == b'scaler-one'
    assert assets._release_bucket.read_bytes('v1/model.pkl') == b'model-two'
    backup_generation = assets._release_bucket.get_metadata('backup/v1/manifest.json').generation
    result = assets.rollback_release()
    assert result.operation_status == 'completed'
    assert assets._release_bucket.read_bytes('v1/model.pkl') == b'model-one'
    assert assets._release_bucket.read_bytes('v1/scaler.pkl') == b'scaler-one'
    assert assets._release_bucket.get_metadata('backup/v1/manifest.json').generation == backup_generation
    assert assets.rollback_release().operation_id == result.operation_id
    assert [file.producer_run_id for file in manifest(assets).files] == [file.producer_run_id for file in backup.files]


def test_extra_file_removal_changes_release_and_full_backup_retains_scaler(project):
    config, feature, model, assets = project
    produce(project, b'one')
    assets.publish_model(extra_files=['feature/scaler.pkl'])
    result = assets.publish_model()
    assert [file.path for file in result.files] == ['model.pkl']
    with pytest.raises(ObjectNotFound):
        assets._release_bucket.get_metadata('v1/scaler.pkl')
    assert assets._release_bucket.read_bytes('backup/v1/scaler.pkl') == b'scaler-one'
    assets.rollback_release()
    assert assets._release_bucket.read_bytes('v1/scaler.pkl') == b'scaler-one'


def test_custom_path_requires_matching_rollback_path(project):
    produce(project, b'one'); assets = project[-1]
    assets.publish_model(path='v1/custom')
    produce(project, b'two'); assets.publish_model(path='v1/custom')
    with pytest.raises(ExecutionConflict):
        assets.rollback_release()
    assert assets.rollback_release(path='v1/custom').release_uri.endswith('/v1/custom')
    assert assets._release_bucket.read_bytes('v1/custom/model.pkl') == b'model-one'


@pytest.mark.parametrize('extra', [['feature/missing'], ['https://host/file'], ['feature/*.pkl'], ['feature/scaler.pkl/'], 'feature/scaler.pkl'])
def test_invalid_extra_selection_fails_before_writing_release(project, extra):
    produce(project, b'one'); assets = project[-1]
    with pytest.raises((ValueError, InvalidArtifact)):
        assets.publish_model(extra_files=extra)
    assert not assets._release_bucket.list_metadata('v1/')
    assert assets._ownership().read()[0].pending_operation is None


def test_missing_current_does_not_destroy_complete_backup_and_rollback_uses_create_only(project):
    produce(project, b'one'); assets = project[-1]; assets.publish_model()
    produce(project, b'two'); assets.publish_model()
    backup_version = assets._release_bucket.get_metadata('backup/v1/manifest.json').generation
    current = assets._release_bucket.get_metadata('v1/model.pkl')
    assets._release_bucket.delete('v1/model.pkl', if_generation_match=current.generation)
    with pytest.raises((InvalidArtifact, ObjectNotFound)):
        assets.publish_model()
    assert assets._release_bucket.get_metadata('backup/v1/manifest.json').generation == backup_version
    assets.rollback_release()
    assert assets._release_bucket.read_bytes('v1/model.pkl') == b'model-one'
    current = assets._release_bucket.get_metadata('v1/model.pkl')
    assets._release_bucket.delete('v1/model.pkl', if_generation_match=current.generation)
    assets.rollback_release()  # Identical logical release with a missing physical member must be repaired.
    assert assets._release_bucket.read_bytes('v1/model.pkl') == b'model-one'


@pytest.mark.parametrize('stage', ['target_reserve', 'backup_prepare', 'backup_copy', 'backup_commit',
                                  'candidate_copy', 'obsolete_cleanup', 'final_commit'])
@pytest.mark.parametrize('after', [False, True])
def test_publication_stages_resume_one_fixed_operation_with_complete_backup(project, monkeypatch, stage, after):
    produce(project, b'one'); assets = project[-1]; assets.publish_model(extra_files=['feature/scaler.pkl'])
    produce(project, b'two')
    release, source = assets._release_bucket, assets._bucket
    methods = {(id(client), name): getattr(client, name) for client, name in
               [(release, 'write_bytes'), (release, 'copy_blob'), (release, 'delete'), (source, 'copy_blob')]}
    faulted = False
    def wrap(client, name):
        def call(*args, **kwargs):
            nonlocal faulted
            key = str(args[0])
            match = False
            if not faulted and name == 'write_bytes' and key.endswith('/manifest.json'):
                value = json.loads(args[1])
                match = ((stage == 'target_reserve' and key == 'v1/manifest.json' and not value['committed'])
                    or (stage == 'backup_prepare' and key == 'backup/v1/manifest.json' and not value['committed'])
                    or (stage == 'backup_commit' and key == 'backup/v1/manifest.json' and value['committed'])
                    or (stage == 'final_commit' and key == 'v1/manifest.json' and value['committed']))
            elif not faulted and name == 'copy_blob':
                match = ((stage == 'backup_copy' and client is release) or (stage == 'candidate_copy' and client is source))
            elif not faulted and stage == 'obsolete_cleanup' and name == 'delete' and key == 'v1/scaler.pkl':
                match = True
            if match: faulted = True
            if match and not after: raise OSError('interrupted before ' + stage)
            value = methods[(id(client), name)](*args, **kwargs)
            if match: raise OSError('response lost after ' + stage)
            return value
        return call
    for client, name in [(release, 'write_bytes'), (release, 'copy_blob'), (release, 'delete'), (source, 'copy_blob')]:
        monkeypatch.setattr(client, name, wrap(client, name))
    with pytest.raises(OperationIncomplete) as failure:
        assets.publish_model()  # Removing scaler is a real change and tests obsolete-file cleanup.
    assert faulted and failure.value.operation_id and failure.value.cause
    result = assets.resume_release(failure.value.operation_id)
    assert result.operation_id == failure.value.operation_id
    assert release.read_bytes('v1/model.pkl') == b'model-two'
    assert release.read_bytes('backup/v1/model.pkl') == b'model-one'
    assert release.read_bytes('backup/v1/scaler.pkl') == b'scaler-one'
    assert manifest(assets, 'backup/v1').committed
    assert not release.list_metadata('v1/scaler.pkl')
    assert assets._ownership().read()[0].pending_operation is None


@pytest.mark.parametrize('after', [False, True])
def test_rollback_copy_interruption_keeps_backup_and_is_resumable(project, monkeypatch, after):
    produce(project, b'one'); assets = project[-1]; assets.publish_model(extra_files=['feature/scaler.pkl'])
    produce(project, b'two'); assets.publish_model()
    source = assets._release_bucket
    before = source.get_metadata('backup/v1/manifest.json').generation
    original = source.copy_blob
    faulted = False
    def interrupted(*args, **kwargs):
        nonlocal faulted
        fail = not faulted
        faulted = True
        if fail and not after: raise OSError('rollback interrupted')
        value = original(*args, **kwargs)
        if fail: raise OSError('rollback response lost')
        return value
    monkeypatch.setattr(source, 'copy_blob', interrupted)
    with pytest.raises(OperationIncomplete) as err:
        assets.rollback_release()
    assets.resume_release(err.value.operation_id)
    assert source.read_bytes('v1/model.pkl') == b'model-one'
    assert source.read_bytes('v1/scaler.pkl') == b'scaler-one'
    assert source.get_metadata('backup/v1/manifest.json').generation == before


def test_no_running_fallback(project):
    from aigear.management.asset_errors import SnapshotNotFound
    config, feature, model, assets = project
    with workflow_step("v1", "training", config):
        model.get_local_path("model").write_bytes(b"unregistered")
        model.upload("model")
    with pytest.raises(SnapshotNotFound):
        assets.publish_model()


def test_attempt_links_delivery_before_execution(project, monkeypatch):
    from aigear.management.delivery import Publisher
    produce(project, b"one")
    config, _, _, assets = project
    execute = Publisher.execute

    def inspect(self):
        state = assets._ownership().read()[0]
        assert state.pending_step.delivery_operation == self.record.operation_id
        return execute(self)

    monkeypatch.setattr(Publisher, "execute", inspect)
    with workflow_step("v1", "release", config):
        first = assets.publish_model()
        assert assets.publish_model().operation_id == first.operation_id
    assert not assets._release_bucket.list_metadata("backup/")
    state = assets._ownership().read()[0]
    key = f"runtime/v1/runs/{state.execution.run_id}/summary.json"
    assert assets._bucket.read_json(key)["delivery_operations"] == {"release": first.operation_id}


def test_unlinked_delivery_cannot_resume(project, monkeypatch):
    from aigear.management.delivery import Publisher
    config, _, _, assets = project
    produce(project, b"first")
    save = Publisher.save
    operations = []

    def interrupted(self, phase=None):
        save(self, phase)
        if not self.record.linked:
            operations.append(self.record.operation_id)
            raise OSError("lost before linking")
    with monkeypatch.context() as patch:
        patch.setattr(Publisher, "save", interrupted)
        with pytest.raises(OSError):
            with workflow_step("v1", "release", config):
                assets.publish_model()
    with pytest.raises(ExecutionConflict, match="Unlinked"):
        assets.resume_release(operations[0], confirm_stopped=lambda _: True)
    assert not assets._release_bucket.list_metadata("v1/")


def test_publish_model_explicit_files_exclude_other_training_outputs(project):
    config, feature, model, assets = project
    with workflow_step("v1", "training", config):
        for scope, name in [(model, "model.pkl"), (model, "debug.txt"), (feature, "scaler.pkl")]:
            scope.get_local_path(name).write_bytes(name.encode())
            scope.upload(name)
        assets.register_snapshot()
    paths = ["training/model.pkl", "feature/scaler.pkl"]
    assets.publish_model(extra_files=["feature/scaler.pkl"])
    assert len(manifest(assets).files) == 3
    plan = assets.publish_model(files=paths, dry_run=True)
    assert {item.path for item in plan.files} == {"model.pkl", "scaler.pkl"}
    assets.publish_model(files=paths[::-1], expected_plan_id=plan.plan_id)
    assert set(assets.release_files_path()) == {"model.pkl", "scaler.pkl"}
    assets.close()
    with pytest.raises(ObjectNotFound):
        assets._release_bucket.get_metadata("v1/debug.txt")
    with pytest.raises(InvalidArtifact):
        assets.publish_model(files=["training/missing.pkl"])
    with pytest.raises(ValueError):
        assets.publish_model(files=paths, extra_files=[])
    with pytest.raises(ValueError):
        assets.publish_model(files=[])
    assets.rollback_release()
    assert len(manifest(assets).files) == 3


def test_interrupted_delivery_retains_summary_identity_after_independent_resume(project, monkeypatch):
    config, _, _, assets = project
    produce(project, b"only")
    bucket = assets._bucket
    copy = bucket.copy_blob
    copies = []
    def lose(*args, **kwargs):
        result = copy(*args, **kwargs)
        copies.append(result)
        raise OSError("response lost")
    monkeypatch.setattr(bucket, "copy_blob", lose)
    with pytest.raises(OperationIncomplete) as error:
        with workflow_step("v1", "release", config):
            assets.publish_model()
    op = error.value.operation_id
    state = assets._ownership().read()[0]
    key = f"runtime/v1/runs/{state.execution.run_id}/summary.json"
    before = bucket.get_metadata(key)
    assert state.execution.status == "failed" and op
    assert bucket.read_json(key)["delivery_operations"] == {"release": op}
    for _ in range(2):
        assert assets.resume_release(op).operation_id == op
    assert bucket.get_metadata(key).generation == before.generation
    assert len(copies) == 1
    assert assets._release_bucket.read_bytes("v1/model.pkl") == b"model-only"
    assert manifest(assets).committed
