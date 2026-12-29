"""Offline acceptance checks for a trusted local wheel, images and exported Job.

Run from the framework root. All paths are local. The optional Job is the JSON
output of gcloud scheduler jobs describe. Never pass a Pub/Sub delivery here.
"""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
FUNCTION = Path("aigear/infrastructure/gcp/function")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check(condition, message):
    if not condition:
        raise ValueError(message)


def verify_package(path, rendered, config):
    with ZipFile(path) as wheel:
        check(wheel.testzip() is None, "Bad zip member")
        check(len(set(wheel.namelist())) == len(wheel.namelist()), "Duplicate wheel member")
        modules = {}
        for source in (ROOT / "src/aigear").rglob("*"):
            if source.suffix in (".py", ".js", ".mjs") and "node_modules" not in source.parts:
                name = source.relative_to(ROOT / "src").as_posix()
                body = wheel.read(name)
                check(source.read_bytes() == body, f"Source mismatch for {name}")
                modules[name] = sha(body)
        files = {}
        for name in ["asset_protocol.js", "snapshot_protocol.js", "management_guard.py", "package.json", "index.js"]:
            body = (rendered / name).read_bytes()
            original = wheel.read((FUNCTION / name).as_posix())
            if name == "index.js":
                gcp = config["aigear"]["gcp"]
                settings = {"PROJECTID": gcp["gcp_project_id"], "PROJECTNAME": config["project_name"],
                            "REGION": gcp["location"], "TOPICSNAME": gcp["pub_sub"]["topic_name"],
                            "VENVBASEDIR": "/opt/venv"}
                for key, value in settings.items():
                    original = original.replace(("{{" + key + "}}").encode(), value.encode())
                check(not re.search(rb"\{\{[A-Z]+\}\}", body), "Unrendered Function configuration")
                check(original.splitlines() == body.splitlines(), "Unexpected rendered Function code")
            else:
                check(body == original, f"Function package mismatch for {name}")
            files[name] = sha(body)
        metadata, = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
        version, = re.findall(r"^Version: (.+)$", wheel.read(metadata).decode().split("\n\n", 1)[0], re.MULTILINE)
    return {"version": version.strip(), "wheel": sha(path.read_bytes()), "modules": len(modules),
            "sources": sha(json.dumps(modules, sort_keys=True).encode()), "rendered": files}


def verify_image(kind, name, package):
    image = subprocess.check_output(["docker", "image", "inspect", "--format={{.Id}}", name], text=True).strip()
    probe = """import hashlib, importlib.metadata, pathlib, json, zipfile, aigear
path, = pathlib.Path('/').glob('aigear-*.whl')
root = pathlib.Path(aigear.__file__).parent.parent
with zipfile.ZipFile(path) as z:
    for key in z.namelist():
        if key.startswith('aigear/') and key.endswith(('.py','.js','.mjs')):
            if (root/key).read_bytes() != z.read(key):
                raise ValueError(key)
print(json.dumps([importlib.metadata.version('aigear'),hashlib.sha256(path.read_bytes()).hexdigest()]))
"""
    result = subprocess.check_output(["docker", "run", "--rm", "--network", "none", image,
                                      f"/opt/venv/{kind}/bin/python", "-c", probe])
    check(json.loads(result) == [package["version"], package["wheel"]], f"Unexpected {kind} package")
    return image


def verify_queue(tasks, config, version, job=None):
    gcp = config["aigear"]["gcp"]
    pipeline = config["pipelines"][version]
    steps = ["fetch_data", "preprocessing", "training", "model_service"]
    check([t["step_name"] for t in tasks] == steps, "Unexpected step order")
    registry = gcp["artifacts"]
    runtime = pipeline.get("runtime", {})
    for task in tasks:
        name = task["step_name"]
        image = registry["ms_image_name" if name == "model_service" else "pl_image_name"]
        default = (f"{gcp['location']}-docker.pkg.dev/{gcp['gcp_project_id']}/"
                   f"{registry['repository_name']}/{image}:{registry['image_tag']}")
        check(task["docker_image"] == runtime.get("images", {}).get(name, default)
              and task.get("input_version") == runtime.get("input_version")
              and task["vm_name"] == pipeline[name]["resources"]["vm_name"], "Wrong image, input or VM")
        check(task["scope"] == "full" and task["pipeline_version"] == version
              and task["train_bucket"] == gcp["bucket"]["train_bucket"]["bucket_name"]
              and task["expected_steps"] == steps[:3] and task["training_step"] == steps[2]
              and not {"runtime_v2", "run_id", "owner_token", "step_attempt_token", "worker_token"} & task.keys(),
              "Unexpected task identity or plan")
    check(tasks[-1]["gke_cluster"] == gcp["kubernetes"]["cluster_name"]
          and tasks[-1]["gke_zone"] == gcp["location"], "Wrong deployment target")
    if job is not None:
        scheduler = pipeline["scheduler"]
        project = "projects/" + gcp["gcp_project_id"]
        target = job["pubsubTarget"]
        check(job["name"] == f"{project}/locations/{gcp['location']}/jobs/{scheduler['name']}"
              and job["schedule"] == scheduler["schedule"] and job["timeZone"] == scheduler["time_zone"]
              and target["topicName"] == f"{project}/topics/{gcp['pub_sub']['topic_name']}"
              and "idempotency_key" not in target.get("attributes", {}), "Wrong stored Job")
        actual = json.loads(base64.b64decode(target["data"], validate=True))
        check(actual == tasks, "Stored Job differs from the proposed queue")
    return sha(json.dumps(tasks, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ["wheel", "rendered", "queue", "config"]:
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--job", type=Path)
    parser.add_argument("--version", default="logistic_regression")
    parser.add_argument("--pl", required=True)
    parser.add_argument("--ms", required=True)
    args = parser.parse_args()

    def load(path):
        return json.loads(path.read_text(encoding="utf-8-sig"))

    result = verify_package(args.wheel, args.rendered, load(args.config))
    result["queue"] = verify_queue(load(args.queue), load(args.config), args.version,
                                   load(args.job) if args.job else None)
    result["job_read_back"] = args.job is not None
    result["images"] = {kind: verify_image(kind, getattr(args, kind), result) for kind in ["pl", "ms"]}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
