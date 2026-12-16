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
                    or not insert.get("targetLink", "").endswith(f"/instances/{name}")):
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
