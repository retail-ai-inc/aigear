"""Compute Engine evidence and managed Pub/Sub handoff for stopped attempts."""
import base64
import json
from urllib.parse import quote

import google.auth
from google.auth.transport.requests import AuthorizedSession

from aigear.management.asset_errors import OperationIncomplete


def session():
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(credentials)


def verified_stop(executor, config):
    try:
        return _verified_stop(executor, config)
    except (OSError, KeyError, ValueError, google.auth.exceptions.GoogleAuthError):
        return False


def _verified_stop(executor, config):
    """Require a completed insert and a matching terminated instance or completed delete."""
    if (executor.project != config.gcp.gcp_project_id or not executor.operation
            or not executor.instance_id or executor.zone not in executor.zones):
        return False
    project = quote(executor.project, safe="")
    base = f"https://compute.googleapis.com/compute/v1/projects/{project}/zones"
    name = quote(executor.vm_name, safe="")
    with session() as client:
        for zone in executor.zones:
            url = f"{base}/{quote(zone, safe='')}"
            response = client.get(f"{url}/instances/{name}", timeout=15)
            if response.status_code != 404:
                response.raise_for_status()
                vm = response.json()
                if (zone != executor.zone or str(vm["id"]) != executor.instance_id
                        or vm["status"] != "TERMINATED"):
                    return False
            if zone != executor.zone:
                continue
            operation = client.get(f"{url}/operations/{quote(executor.operation, safe='')}", timeout=15)
            operation.raise_for_status()
            insert = operation.json()
            if (insert.get("status") != "DONE" or insert.get("error") or insert.get("operationType") != "insert"
                    or str(insert.get("targetId")) != executor.instance_id
                    or not insert.get("targetLink", "").endswith(f"/projects/{project}/zones/{zone}/instances/{name}")):
                return False
            if response.status_code == 404:
                operations = client.get(f"{url}/operations", params={"filter": f"targetId = {executor.instance_id}"},
                                        timeout=15)
                operations.raise_for_status()
                if not any(item.get("operationType") == "delete" and item.get("status") == "DONE"
                           and not item.get("error") and item.get("targetLink") == insert["targetLink"]
                           and str(item.get("targetId")) == executor.instance_id
                           for item in operations.json().get("items", [])):
                    return False
    return True


def publish_successor(config, manifest):
    plan = manifest.runtime
    run = manifest.execution
    if not plan.queue or run.current_step not in run.committed_steps:
        raise OperationIncomplete("No committed predecessor", phase="handoff")
    identity = dict(run_id=run.run_id, run_started_at_utc=run.run_started_at.isoformat(),
                    train_bucket=config.gcp.bucket.train_bucket.bucket_name,
                    pipeline_version=manifest.pipeline_version, step_name=run.current_step,
                    owner_token=run.owner_token, step_attempt_token=run.step_attempt_token)
    payload = dict(done=True, asset_context=identity, next_tasks=plan.queue[len(run.committed_steps):])
    topic = config.gcp.pub_sub.topic_name
    project = config.gcp.gcp_project_id
    url = f"https://pubsub.googleapis.com/v1/projects/{quote(project, safe='')}/topics/{quote(topic, safe='')}:publish"
    message = base64.b64encode(json.dumps(payload).encode()).decode()
    with session() as client:
        response = client.post(url, json={"messages": [{"data": message}]}, timeout=30)
        response.raise_for_status()
        return response.json()["messageIds"][0]


def _matches_spec(desired, live):
    if isinstance(desired, dict):
        return isinstance(live, dict) and all(k in live and _matches_spec(v, live[k]) for k, v in desired.items())
    if isinstance(desired, list):
        return isinstance(live, list) and len(desired) == len(live) and all(
            _matches_spec(a, b) for a, b in zip(desired, live))
    return desired == live


def _ready_revision(obj, pods):
    spec = obj["spec"]
    count = spec.get("replicas", 1)
    status = obj.get("status", {})
    release = spec["template"]["metadata"]["annotations"]["aigear.io/release"]
    if (not release or count < 1 or len(pods) != count
            or status.get("observedGeneration") != obj["metadata"]["generation"]
            or any(status.get(key) != count for key in
                   ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))):
        raise OperationIncomplete("Rollout is incomplete", phase="deployment")
    for pod in pods:
        meta = pod["metadata"]
        ids = [item.get("value") for container in pod["spec"]["containers"]
               for item in container.get("env", []) if item["name"] == "AIGEAR_RELEASE_ID"]
        if (meta.get("deletionTimestamp") or ids != [release]
                or meta.get("annotations", {}).get("aigear.io/release") != release
                or not any(c["type"] == "Ready" and c["status"] == "True"
                           for c in pod["status"].get("conditions", []))):
            raise OperationIncomplete("Pod release unconfirmed", phase="deployment")
    return release


def deployment_evidence(intent, config, version):
    """Read the named cluster with an isolated kubeconfig. No apply or rollback."""
    import os
    import subprocess
    import tempfile
    import shutil
    from .pipeline_runtime import digest

    if (intent.project, intent.location, intent.cluster) != (
            config.gcp.gcp_project_id, config.gcp.location, config.gcp.kubernetes.cluster_name):
        raise OperationIncomplete("Deployment target changed", phase="deployment")
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, KUBECONFIG=os.path.join(tmp, "config"))

        def query(*args):
            cmd = [shutil.which(args[0]) or args[0], *args[1:]]
            return subprocess.run(cmd, check=True, env=env, capture_output=True, timeout=30).stdout

        query("gcloud", "container", "clusters", "get-credentials", intent.cluster,
              "--region", intent.location, "--project", intent.project)
        for target in intent.targets:
            ns = target.namespace
            obj = json.loads(query("kubectl", "get", target.resource, "-n", ns, "-o", "json"))
            meta = obj["metadata"]
            tags = meta["annotations"]
            desired = json.loads(tags["kubectl.kubernetes.io/last-applied-configuration"]).get("spec", {})
            if (meta.get("deletionTimestamp") or meta.get("namespace", "default") != ns
                    or obj["kind"].lower() + "/" + meta["name"] != target.resource
                    or tags.get("aigear.io/attempt") != intent.attempt_id
                    or tags.get("aigear.io/run") != intent.run_id
                    or tags.get("aigear.io/manifest") != intent.manifest_digest
                    or tags.get("aigear.io/config") != target.config_digest
                    or digest(desired) != target.config_digest or not _matches_spec(desired, obj.get("spec", {}))):
                raise OperationIncomplete("Resource does not match deployment intent", phase="deployment")
            result = dict(resource=target.resource, namespace=ns, uid=meta["uid"],
                          resource_version=meta["resourceVersion"], manifest_images=target.images)
            if target.images:
                selector = obj["spec"]["selector"]["matchLabels"]
                if not selector:
                    raise OperationIncomplete("Missing pod selector", phase="deployment")
                labels = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
                pods = json.loads(query("kubectl", "get", "pods", "-n", ns, "-l", labels, "-o", "json"))["items"]
                release = _ready_revision(obj, pods)
                bucket = quote(config.gcp.bucket.release_bucket.bucket_name, safe="")
                key = quote(version + "/manifest.json", safe="")
                with session() as client:
                    response = client.get(f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{key}?alt=media",
                                          timeout=20)
                    response.raise_for_status()
                    current = response.json()
                if (current.get("pipeline_version") != version or current.get("operation_id") != release
                        or current.get("committed") is not True or current.get("pending_operation")):
                    raise OperationIncomplete("Published release changed", phase="deployment")
                result.update(release_id=release, generation=meta["generation"])
                observed = []
                for pod in pods:
                    statuses = {c["name"]: c for c in pod["status"]["containerStatuses"]}
                    if [c["image"] for c in pod["spec"]["containers"]] != target.images:
                        raise OperationIncomplete("Pod version mismatch", phase="deployment")
                    for container in pod["spec"]["containers"]:
                        status = statuses[container["name"]]
                        image_id = status["imageID"]
                        image = container["image"]
                        if not status.get("ready") or not image_id or not status["state"].get("running") or (
                                "@sha256:" in image and not image_id.endswith(image.split("@")[-1])):
                            raise OperationIncomplete("Pod image unconfirmed", phase="deployment")
                        observed.append((pod["metadata"]["uid"], image_id))
                if not observed:
                    raise OperationIncomplete("No pod image evidence", phase="deployment")
                result["pod_images"] = sorted(observed)
            results.append(result)
    return results
