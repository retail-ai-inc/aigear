"""Standalone VM-native deployment fence; uses only the image's Python stdlib.

The Cloud Function embeds this file into its startup script. It runs around
native kubectl commands, which cannot use the application container's context.
"""
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
import sys
from urllib.parse import quote, urlencode
from urllib.request import Request
from uuid import uuid4
from datetime import datetime, timezone
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection, HTTPException


METADATA_ENDPOINT = 'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token'


@contextmanager
def google_request(request, timeout):
    # Connect directly to fixed hosts. Never follow redirects with credentials.
    if request.full_url == METADATA_ENDPOINT and request.get_method() == "GET":
        connection = HTTPConnection("metadata.google.internal", timeout=timeout)
    elif request.type == "https" and request.host == "storage.googleapis.com":
        connection = HTTPSConnection("storage.googleapis.com", timeout=timeout)
    else:
        raise ValueError("Unexpected deployment endpoint")
    try:
        connection.request(request.get_method(), request.selector, request.data, dict(request.header_items()))
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                raise OSError(f"Deployment request failed with HTTP {response.status}")
            yield response
    finally:
        connection.close()


def release_id(identity, read):
    key = quote(identity["pipeline_version"] + "/manifest.json", safe="")
    bucket = quote(identity["release_bucket"], safe="")
    release = read(f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{key}?alt=media")
    if (release.get("committed") is not True or release.get("pending_operation")
            or release.get("manifest_type") != "release"
            or release.get("pipeline_version") != identity["pipeline_version"]
            or not release.get("operation_id")
            or (identity.get("scope") == "full" and release["root"]["asset_id"] != identity["run_id"])):
        raise RuntimeError("No matching committed release")
    return release["operation_id"]


def immutable_image(image):
    if re.fullmatch(r".+@sha256:[0-9a-f]{64}", image):
        return image
    repository = re.sub(r":[^/]+$", "", image)
    info = json.loads(subprocess.check_output(["docker", "image", "inspect", image], timeout=20))[0]
    matches = [ref for ref in info["RepoDigests"]
               if re.fullmatch(re.escape(repository) + r"@sha256:[0-9a-f]{64}", ref)]
    if len(matches) != 1:
        raise RuntimeError("Cannot identify the pulled service image")
    return matches[0]


def bind_release(resources, identity, operation):
    deployment, = [obj for obj in resources if obj["kind"] == "Deployment"]
    template = deployment["spec"]["template"]
    image = immutable_image(identity["docker_image"])
    repository = image.split("@")[0]
    container, = [c for c in template["spec"]["containers"]
                  if re.sub(r":[^/]+$", "", c["image"].split("@")[0]) == repository]
    if not container.get("readinessProbe") or not container.get("startupProbe"):
        raise ValueError("Service requires startup and readiness probes")
    container["image"] = image
    env = [v for v in container.get("env", []) if v["name"] != "AIGEAR_RELEASE_ID"]
    container["env"] = env + [dict(name="AIGEAR_RELEASE_ID", value=operation)]
    template.setdefault("metadata", {}).setdefault("annotations", {})["aigear.io/release"] = operation


def wait_available(intent, operation, timeout=300):
    target, = [t for t in intent["targets"] if t["resource"].startswith("deployment/")]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        obj = json.loads(subprocess.check_output(
            ["kubectl", "get", target["resource"], "-n", target["namespace"], "-o", "json"], timeout=20))
        meta, spec, status = obj["metadata"], obj["spec"], obj.get("status", {})
        tags = meta["annotations"]
        template = spec["template"]
        if (meta.get("deletionTimestamp") or tags.get("aigear.io/run") != intent["run_id"]
                or tags.get("aigear.io/attempt") != intent["attempt_id"]
                or template["metadata"]["annotations"].get("aigear.io/release") != operation
                or [c["image"] for c in template["spec"]["containers"]] != target["images"]):
            raise RuntimeError("Deployment superseded")
        count = spec.get("replicas", 1)
        if (count > 0 and not status.get("terminatingReplicas")
                and status.get("observedGeneration") == meta["generation"]
                and all(status.get(k) == count for k in
                        ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))):
            return
        time.sleep(2)
    raise TimeoutError("Service did not become ready")


def deployment_intent(identity, path, operation=None):
    # kubectl can print successive JSON objects for a multi-document input.
    stream = path.read_text(encoding="utf-8").strip()
    decoder = json.JSONDecoder()
    resources = []
    while stream:
        item, end = decoder.raw_decode(stream)
        resources.extend(item["items"] if item.get("kind") == "List" else [item])
        stream = stream[end:].lstrip()
    document = resources[0] if len(resources) == 1 else dict(apiVersion="v1", kind="List", items=resources)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if operation:
        bind_release(resources, identity, operation)
    attempt = hashlib.sha256(identity["step_attempt_token"].encode()).hexdigest()[:12]
    targets = []
    for obj in resources:
        meta = obj["metadata"]
        annotations = meta.setdefault("annotations", {})
        annotations.update({"aigear.io/run": identity["run_id"], "aigear.io/attempt": attempt,
                            "aigear.io/manifest": digest})
        spec = obj.get("spec", {})
        containers = spec.get("template", {}).get("spec", {}).get("containers", [])
        config = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        annotations["aigear.io/config"] = config
        targets.append(dict(namespace=meta.get("namespace") or "default",
                            resource=obj["kind"].lower() + "/" + meta["name"],
                            images=[container["image"] for container in containers], config_digest=config))
    if not targets:
        raise ValueError("No deployment targets")
    path.write_text(json.dumps(document), encoding="utf-8")
    return dict(project=identity["gke_project"], location=identity["gke_zone"], cluster=identity["gke_cluster"],
                namespace=targets[0]["namespace"], resource=targets[0]["resource"], targets=targets,
                run_id=identity["run_id"], attempt_id=attempt, manifest_digest=digest)


def guard(mode, identity, worker=None, path=None):
    request = Request(METADATA_ENDPOINT,
                      headers={'Metadata-Flavor': 'Google'})
    with google_request(request, timeout=30) as response:
        token = json.load(response)['access_token']
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
    bucket = quote(identity['train_bucket'], safe='')
    key = 'running/' + identity['pipeline_version'] + '/manifest.json'
    resource = 'https://storage.googleapis.com/storage/v1/b/' + bucket + '/o/' + quote(key, safe='')
    def read(url):
        with google_request(Request(url, headers=headers), timeout=30) as response:
            return json.load(response)
    def load():
        meta = read(resource)
        generation = meta['generation']
        manifest = read(resource + '?' + urlencode({'alt': 'media', 'generation': generation,
                                                   'ifGenerationMatch': generation}))
        return manifest, generation

    def matches(execution):
        return (
            execution['run_id'], execution['owner_token'], execution['current_step'], execution['step_attempt_token']
        ) == (identity['run_id'], identity['owner_token'], identity['step_name'], identity['step_attempt_token'])

    def committed(execution, manifest):
        return (bool(worker) and matches(execution) and execution.get('native_commit_worker') == worker
                and identity['step_name'] in execution['committed_steps'] and not manifest.get('pending_step'))

    manifest, generation = load()
    execution = manifest['execution']
    if (manifest['schema_version'] != 2
            or not (manifest.get("runtime") or {}).get("executor", {}).get("vm_name")
            or identity["step_name"] != "model_service"
            or manifest["runtime"]["requested_steps"][:len(execution["committed_steps"])] != execution["committed_steps"]
            or (not committed(execution, manifest) and manifest["runtime"]["requested_steps"][
                len(execution["committed_steps"]):][:1] != [identity["step_name"]])
            or manifest['pipeline_version'] != identity['pipeline_version'] or not matches(execution)):
        raise RuntimeError('Deployment attempt no longer owns the workspace')
    if manifest.get('reader_tokens') or manifest.get('pending_operation') or manifest['steps'].get(identity['step_name'], {}).get('outputs'):
        raise RuntimeError('Deployment cannot reuse artifact output or pending work')
    if mode == 'claim':
        if execution.get('terminal_status') or execution['status'] != 'waiting' or execution.get('worker_token') or manifest.get('pending_step') or identity['step_name'] in execution['committed_steps']:
            raise RuntimeError('Deployment attempt has already been claimed')
        worker = uuid4().hex
        execution.update(status='running', worker_token=worker)
        manifest['pending_step'] = dict(run_id=identity['run_id'], step_name=identity['step_name'],
            step_attempt_token=identity['step_attempt_token'], inputs=[], outputs=[], writes=[], writes_started=False)
    elif mode in {"intent", "applied", "unknown", "commit"}:
        if committed(execution, manifest):
            return worker
        pending = manifest.get('pending_step')
        if execution['status'] != 'running' or execution.get('worker_token') != worker or not pending or pending['outputs'] or pending['inputs'] or pending['writes_started']:
            raise RuntimeError('Deployment worker cannot commit this attempt')
        if not worker or execution.get("terminal_status") or any(
                pending[key] != identity[key] for key in ("run_id", "step_name", "step_attempt_token")):
            raise RuntimeError("Invalid pending attempt")
        if mode == "intent":
            if path is None:
                raise ValueError('Missing deployment path')
            if pending.get("deployment"):
                raise RuntimeError("Deployment already started")
            if identity.get("docker_image") and not identity.get("release_bucket"):
                raise ValueError("Regenerate scheduler queue with release_bucket")
            operation = release_id(identity, read) if identity.get("release_bucket") else None
            pending["deployment"] = deployment_intent(identity, path, operation)
        elif mode != "commit":
            if mode == "applied" and identity.get("release_bucket"):
                operation = release_id(identity, read)
                wait_available(pending["deployment"], operation)
                if release_id(identity, read) != operation:
                    raise RuntimeError("Release changed during rollout")
            pending["deployment"]["apply_result"] = mode
        else:
            if pending.get("deployment", {}).get("apply_result") != "applied":
                raise RuntimeError("Deployment is not confirmed")
            execution['committed_steps'].append(identity['step_name'])
            execution.update(status='waiting', worker_token=None, native_commit_worker=worker)
            manifest['pending_step'] = None
    else:
        raise ValueError('Unknown deployment transition')
    manifest['revision'] += 1
    manifest['updated_at'] = datetime.now(timezone.utc).isoformat()
    url = 'https://storage.googleapis.com/upload/storage/v1/b/' + bucket + '/o?' + urlencode({
        'uploadType': 'media', 'name': key, 'ifGenerationMatch': generation})
    try:
        with google_request(Request(url, data=json.dumps(manifest).encode(), headers=headers, method='POST'), timeout=30):
            pass
    except (OSError, HTTPException):
        # A response can be lost after GCS commits. Confirm this exact attempt
        # before allowing the startup script to continue to its next action.
        current, _ = load()
        actual = current['execution']
        if mode == 'claim':
            if not matches(actual) or actual.get('worker_token') != worker or actual['status'] != 'running':
                raise
        elif mode in {"intent", "applied", "unknown"}:
            if not matches(actual) or actual.get("worker_token") != worker or current.get("pending_step") != pending:
                raise
        elif not committed(actual, current):
            raise
    return worker


if __name__ == '__main__':
    print(guard(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], Path(sys.argv[4]) if sys.argv[4] else None))
