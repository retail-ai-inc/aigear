import pytest

from aigear.management.asset_errors import OperationIncomplete
from aigear.management.runtime_cloud import _ready_revision


@pytest.mark.parametrize("fault", ["old", "terminating", "generation", "missing", "not-ready", "env", "pending"])
def test_same_image_rollout_evidence(fault):
    tags = {"aigear.io/release": "B"}
    obj = dict(metadata=dict(generation=2), spec=dict(template=dict(metadata=dict(annotations=tags))),
               status=dict(observedGeneration=2, replicas=1, updatedReplicas=1, readyReplicas=1, availableReplicas=1))
    container = dict(image="same", env=[dict(name="AIGEAR_RELEASE_ID", value="B")])
    pod = dict(metadata=dict(annotations=tags.copy()), spec=dict(containers=[container]),
               status=dict(conditions=[dict(type="Ready", status="True")]))
    pods = [pod]
    assert _ready_revision(obj, pods) == "B"
    if fault == "old":
        pod["metadata"]["annotations"]["aigear.io/release"] = "A"
    elif fault == "terminating":
        pod["metadata"]["deletionTimestamp"] = "now"
    elif fault == "generation":
        obj["status"]["observedGeneration"] = 1
    elif fault == "pending":
        obj["status"]["availableReplicas"] = 0
    elif fault == "missing":
        pods.clear()
    elif fault == "not-ready":
        pod["status"]["conditions"].clear()
    else:
        container["env"][0]["value"] = "A"
    with pytest.raises(OperationIncomplete):
        _ready_revision(obj, pods)


@pytest.mark.parametrize("published", ["A", "B", "pending"])
def test_collect_evidence_checks_gcs_and_live_resources(monkeypatch, published):
    import json
    import subprocess
    from contextlib import nullcontext
    from types import SimpleNamespace as NS

    from aigear.management import runtime_cloud
    from aigear.management.pipeline_runtime import digest

    image = "reg/ms@sha256:" + "c" * 64
    container = dict(name="ms", image=image, env=[dict(name="AIGEAR_RELEASE_ID", value="B")])
    template = dict(metadata=dict(annotations={"aigear.io/release": "B"}), spec=dict(containers=[container]))
    spec = dict(selector=dict(matchLabels=dict(app="ms")), template=template)
    tags = {"aigear.io/run": "run", "aigear.io/attempt": "attempt", "aigear.io/manifest": "manifest",
            "aigear.io/config": digest(spec), "kubectl.kubernetes.io/last-applied-configuration": json.dumps(dict(spec=spec))}
    deploy = dict(kind="Deployment", spec=spec, metadata=dict(name="ms", uid="dep", generation=2,
                  resourceVersion="3", annotations=tags), status=dict(observedGeneration=2, replicas=1,
                  updatedReplicas=1, readyReplicas=1, availableReplicas=1))
    pod = dict(metadata=dict(uid="new", annotations={"aigear.io/release": "B"}), spec=template["spec"],
               status=dict(conditions=[dict(type="Ready", status="True")], containerStatuses=[
                   dict(name="ms", ready=True, imageID=image, state=dict(running=dict(startedAt="now")))]))
    target = NS(namespace="default", resource="deployment/ms", config_digest=digest(spec), images=[image])
    intent = NS(project="p", location="r", cluster="gke", targets=[target], run_id="run",
                attempt_id="attempt", manifest_digest="manifest")
    config = NS(gcp=NS(gcp_project_id="p", location="r", kubernetes=NS(cluster_name="gke"),
                       bucket=NS(release_bucket=NS(bucket_name="published"))))
    calls = iter([{}, deploy, dict(items=[pod])])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: NS(stdout=json.dumps(next(calls)).encode()))
    def read(url, timeout):
        assert url.endswith("/published/o/v1%2Fmanifest.json?alt=media")
        return NS(raise_for_status=lambda: None, json=lambda: dict(pipeline_version="v1",
                  operation_id="A" if published == "A" else "B", committed=True, pending_operation=published=="pending"))
    monkeypatch.setattr(runtime_cloud, "session", lambda: nullcontext(NS(get=read)))
    if published == "B":
        assert runtime_cloud.deployment_evidence(intent, config, "v1")[0]["pod_images"] == [("new", image)]
    else:
        with pytest.raises(OperationIncomplete, match="Published release changed"):
            runtime_cloud.deployment_evidence(intent, config, "v1")
