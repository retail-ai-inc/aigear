import copy
import importlib.util
import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from aigear.management.manifest import WorkspaceManifest

SOURCE = Path(__file__).parents[3] / 'src/aigear/infrastructure/gcp/function/management_guard.py'


@pytest.fixture
def guard():
    spec = importlib.util.spec_from_file_location('vm_management_guard', SOURCE)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://storage.googleapis.com/o",
    "https://storage.googleapis.com.example.org/o", "http://metadata.google.internal/other",
])
def test_reject_unexpected_endpoint(guard, url):
    with pytest.raises(ValueError, match="Unexpected deployment endpoint"):
        with guard.google_request(guard.Request(url), timeout=30):
            pytest.fail("Unexpected connection")


def test_storage_redirect_is_not_followed(guard, monkeypatch):
    from unittest.mock import MagicMock

    connection = MagicMock()
    connection.getresponse.return_value.__enter__.return_value.status = 302
    monkeypatch.setattr(guard, "HTTPSConnection", lambda host, timeout: connection)
    request = guard.Request("https://storage.googleapis.com/o?generation=1")
    with pytest.raises(OSError, match="HTTP 302"):
        with guard.google_request(request, timeout=30):
            pytest.fail("Unexpected redirect")
    connection.request.assert_called_once_with("GET", "/o?generation=1", None, {})
    connection.close.assert_called_once()


@pytest.fixture
def supervisor(guard, monkeypatch, tmp_path):
    identity = dict(run_id='run-a', owner_token='owner', step_attempt_token='attempt',
                    step_name='model_service', gke_project='project', gke_zone='region', gke_cluster='cluster', train_bucket='train', pipeline_version='v1')
    manifest = dict(schema_version=2, runtime=dict(scope="full", requested_steps=["model_service"],
                    digest="fixed", executor=dict(vm_name="vm", project="project", zones=["a"], phase="created")), manifest_type='workspace', pipeline_version='v1', revision=1,
                    updated_at='2026-11-09T00:00:00Z', steps={}, execution=dict(run_id='run-a',
                    run_started_at='2026-11-09T00:00:00Z', owner_token='owner', step_attempt_token='attempt',
                    current_step='model_service', committed_steps=[], status='waiting'))
    state = dict(manifest=manifest, generation='9007199254740993', requests=[])
    def transport(request, timeout):
        state['requests'].append(request)
        query = parse_qs(urlsplit(request.full_url).query)
        if 'metadata.google.internal' in request.full_url:
            value = {'access_token': 'ephemeral-token'}
        elif request.get_method() == 'POST':
            assert query['ifGenerationMatch'] == [state['generation']]
            state['manifest'] = json.loads(request.data)
            WorkspaceManifest.model_validate(state['manifest'])
            state['generation'] = str(int(state['generation']) + 1)
            value = {}
        elif query.get('alt') == ['media']:
            assert query['generation'] == query['ifGenerationMatch'] == [state['generation']]
            value = state['manifest']
        else:
            value = {'generation': state['generation']}
        return io.BytesIO(json.dumps(value).encode())
    monkeypatch.setattr(guard, 'google_request', transport)
    state["path"] = tmp_path / "deploy.json"
    state["path"].write_text(json.dumps(dict(kind="Deployment", metadata=dict(name="model"), spec={})))
    return guard, identity, state


def applied(guard, identity, worker, state):
    guard.guard("intent", identity, worker, state["path"])
    annotations = json.loads(state["path"].read_text())["metadata"]["annotations"]
    assert annotations["aigear.io/run"] == identity["run_id"]
    assert worker not in annotations.values() and identity["step_attempt_token"] not in annotations.values()
    guard.guard("applied", identity, worker)


def test_native_management_claim_and_commit_use_exact_generations(supervisor):
    guard, identity, state = supervisor
    worker = guard.guard('claim', identity)
    assert state['manifest']['execution']['worker_token'] == worker
    assert state['manifest']['pending_step']['writes'] == []
    with pytest.raises(RuntimeError):
        guard.guard('claim', identity)
    with pytest.raises(RuntimeError):
        guard.guard('commit', identity, 'another-worker')
    applied(guard, identity, worker, state)
    guard.guard('commit', identity, worker)
    assert state['manifest']['execution']['committed_steps'] == ['model_service']
    assert state['manifest']['execution']['status'] == 'waiting'
    assert state['manifest']['pending_step'] is None
    with pytest.raises(RuntimeError):
        guard.guard('claim', identity)


def test_native_management_rejects_old_attempt_before_write(supervisor):
    guard, identity, state = supervisor
    before = copy.deepcopy(state['manifest'])
    with pytest.raises(RuntimeError):
        guard.guard('claim', {**identity, 'step_attempt_token': 'obsolete'})
    assert state['manifest'] == before
    assert not any(request.get_method() == 'POST' for request in state['requests'])


def test_native_management_cannot_reuse_old_artifact_outputs(supervisor):
    guard, identity, state = supervisor
    state['manifest']['steps']['model_service'] = {'outputs': [{'path': 'training/model'}]}
    with pytest.raises(RuntimeError):
        guard.guard('claim', identity)
    assert state['generation'] == '9007199254740993'

@pytest.mark.parametrize('lose_response', [False, True])
def test_native_deployment_can_deliver_success_after_commit(supervisor, monkeypatch, lose_response):
    import subprocess

    guard, identity, state = supervisor
    worker = guard.guard('claim', identity)
    applied(guard, identity, worker, state)
    transport = guard.google_request

    def lose_one_commit_response(request, timeout):
        response = transport(request, timeout)
        if (lose_response and request.get_method() == 'POST'
                and json.loads(request.data)['execution'].get('native_commit_worker') == worker):
            raise TimeoutError('GCS committed but its response was lost')
        return response

    monkeypatch.setattr(guard, 'google_request', lose_one_commit_response)
    assert guard.guard('commit', identity, worker) == worker
    generation = state['generation']
    assert guard.guard('commit', identity, worker) == worker
    assert state['generation'] == generation
    with pytest.raises(RuntimeError):
        guard.guard('commit', identity, 'another-worker')
    protocol = SOURCE.with_name('asset_protocol.js').as_uri()
    script = f"""
import fs from 'node:fs';
import {{ CloudRunProtocol }} from {json.dumps(protocol)};
const {{ manifest, identity }} = JSON.parse(fs.readFileSync(0, 'utf8'));
const store = {{
  manifest,
  async archive() {{}},
  async read() {{ return {{ manifest: structuredClone(this.manifest), generation: '1' }}; }},
  async write(value) {{ this.manifest = structuredClone(value); return this.manifest; }},
}};
let sealed = 0;
const run = new CloudRunProtocol(store);
const seal = async () => {{ sealed++; }};
await run.terminal(identity, true, seal);
await run.terminal(identity, true, seal);
console.log(JSON.stringify({{ status: store.manifest.execution.status, sealed }}));
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            input=json.dumps(dict(manifest=state['manifest'], identity=identity)),
                            capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(result.stdout) == {'status': 'succeeded', 'sealed': 1}


def test_guard_binds_every_resource_from_kubectl_stream(supervisor):
    guard, identity, state = supervisor
    worker = guard.guard("claim", identity)
    path = state["path"]
    path.write_text(path.read_text() + '\n{"kind":"Service","metadata":{"name":"svc","namespace":"test"}}')
    guard.guard("intent", identity, worker, path)
    targets = state["manifest"]["pending_step"]["deployment"]["targets"]
    assert [(t["namespace"], t["resource"]) for t in targets] == [("default", "deployment/model"), ("test", "service/svc")]
    assert all(item["metadata"]["annotations"]["aigear.io/run"] == "run-a"
               for item in json.loads(path.read_text())["items"])


def test_release_rollout_is_pinned_and_waits_for_updated_ready_replicas(supervisor, monkeypatch):
    guard, identity, state = supervisor
    image = "registry/ms@sha256:" + "a" * 64
    identity.update(docker_image=image, scope="full", release_bucket="service")
    release = dict(committed=True, pipeline_version="v1", manifest_type="release",
                   operation_id="release-a", root=dict(asset_id="run-a"))
    assert guard.release_id(identity, lambda _: release) == "release-a"
    with pytest.raises(RuntimeError):
        guard.release_id(identity, lambda _: dict(release, root=dict(asset_id="other")))
    template = dict(spec=dict(containers=[dict(image="registry/ms:latest",
                    readinessProbe={"grpc": {}}, startupProbe={"exec": {}})]))
    obj = dict(kind="Deployment", metadata=dict(name="ms"), spec=dict(template=template))
    path = state["path"]
    path.write_text(json.dumps(obj))
    intent = guard.deployment_intent(identity, path, "release-a")
    live = json.loads(path.read_text())
    live["metadata"]["generation"] = 2
    container = live["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == image
    assert container["env"] == [dict(name="AIGEAR_RELEASE_ID", value="release-a")]
    ready = dict(replicas=1, updatedReplicas=1, readyReplicas=1, availableReplicas=1, observedGeneration=2)
    states = [dict(ready, observedGeneration=1), dict(ready, replicas=2), dict(ready, terminatingReplicas=1),
              dict(ready, readyReplicas=0), ready]
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    monkeypatch.setattr(guard.subprocess, "check_output", lambda *a, **kw: json.dumps(dict(live, status=states.pop(0))))
    guard.wait_available(intent, "release-a")
    assert not states
    states.append(ready)
    with pytest.raises(RuntimeError, match="superseded"):
        guard.wait_available(intent, "release-b")
    with pytest.raises(TimeoutError):
        guard.wait_available(intent, "release-a", timeout=0)
    guard.bind_release([live], identity, "release-b")
    assert live["spec"]["template"]["metadata"]["annotations"]["aigear.io/release"] == "release-b"
    assert len(container["env"]) == 1
    del container["startupProbe"]
    with pytest.raises(ValueError):
        guard.bind_release([live], identity, "release-c")


def test_tag_resolution_requires_one_matching_digest(supervisor, monkeypatch):
    guard, _, _ = supervisor
    repo = "registry:5050/ms"
    image = repo + "@sha256:" + "1" * 64
    digests = ["registry:5050/other@sha256:" + "2" * 64]
    monkeypatch.setattr(guard.subprocess, "check_output", lambda *a, **kw: json.dumps([dict(RepoDigests=digests)]))
    with pytest.raises(RuntimeError):
        guard.immutable_image(repo + ":latest")
    digests.append(image)
    assert guard.immutable_image(repo + ":latest") == image
    digests.append(repo + "@sha256:" + "3" * 64)
    with pytest.raises(RuntimeError):
        guard.immutable_image(repo + ":latest")
