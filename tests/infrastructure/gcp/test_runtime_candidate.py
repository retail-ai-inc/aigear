"""Job readback checks with local fixtures only."""
import base64
import copy
import json
from pathlib import Path

import pytest

from tests.infrastructure.gcp.verify_runtime_candidate import verify_queue


@pytest.mark.parametrize("change", ["topic", "schedule", "constant_key", "truncated", "target", "image"])
def test_candidate_job_readback_rejects_drift(change):
    tasks = json.loads(Path(__file__).with_name("runtime-v2.json").read_text(encoding="utf-8"))["tasks"]
    last = tasks[-1]
    pipeline = {task["step_name"]: {"resources": {"vm_name": task["vm_name"]}} for task in tasks}
    pipeline.update(runtime={"input_version": tasks[0]["input_version"],
                             "images": {t["step_name"]: t["docker_image"] for t in tasks}},
                    scheduler={"name": "job", "schedule": "0 0 * * *", "time_zone": "Asia/Tokyo"})
    config = {"pipelines": {"v1": pipeline}, "aigear": {"gcp": {
        "gcp_project_id": "project", "location": last["gke_zone"], "pub_sub": {"topic_name": "topic"},
        "artifacts": {"pl_image_name": "pl", "ms_image_name": "ms", "repository_name": "repo", "image_tag": "latest"},
        "bucket": {"train_bucket": {"bucket_name": tasks[0]["train_bucket"]}},
        "kubernetes": {"cluster_name": last["gke_cluster"]},
    }}}

    def encode(payload):
        return base64.b64encode(json.dumps(payload).encode()).decode()

    job = {"name": f"projects/project/locations/{last['gke_zone']}/jobs/job",
           "schedule": "0 0 * * *", "timeZone": "Asia/Tokyo",
           "pubsubTarget": {"topicName": "projects/project/topics/topic", "data": encode(tasks)}}
    assert verify_queue(tasks, config, "v1", job) == verify_queue(tasks, config, "v1")
    changed = copy.deepcopy(tasks)
    if change == "topic":
        job["pubsubTarget"]["topicName"] = "projects/project/topics/wrong"
    elif change == "schedule":
        job["schedule"] = "1 0 * * *"
    elif change == "constant_key":
        job["pubsubTarget"]["attributes"] = {"idempotency_key": "constant"}
    elif change == "truncated":
        job["pubsubTarget"]["data"] = encode(tasks[:-1])
    elif change == "target":
        changed[-1]["gke_cluster"] = "other"
        job["pubsubTarget"]["data"] = encode(changed)
    else:
        changed[-1]["docker_image"] = "other"
        job["pubsubTarget"]["data"] = encode(changed)
    with pytest.raises(ValueError):
        verify_queue(changed, config, "v1", job)
