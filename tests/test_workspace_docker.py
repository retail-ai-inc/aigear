"""Run with AIGEAR_TEST_WHEEL set to a freshly built wheel path (requires Docker and uv)."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest

STEPS = {
    "fetch_data/load.py": """
from pathlib import Path
def fetch_data(pipeline_version):
    assert pipeline_version == 'custom_v1'
    Path("data.json").write_text("[-2, -1, 1, 2]")
""",
    "preprocessing/feature_processing.py": """
import json
from pathlib import Path
def feature_processing(pipeline_version):
    rows = [[value] for value in json.loads(Path("data.json").read_text())]
    Path("features.json").write_text(json.dumps(rows))
""",
    "training/train.py": """
import json
import pickle
from pathlib import Path
from sklearn.linear_model import LogisticRegression
def train_model(pipeline_version):
    rows = json.loads(Path("features.json").read_text())
    model = LogisticRegression().fit(rows, [0, 0, 1, 1])
    Path("model.pkl").write_bytes(pickle.dumps(model))
""",
    "model_service/service.py": """
import pickle
from pathlib import Path
class ModelService:
    def __init__(self):
        self.model = pickle.loads(Path("model.pkl").read_bytes())
    def predict(self, data):
        return self.model.predict([data["features"]]).tolist()
""",
}


def check_model(root, compose):
    import grpc
    from aigear.service.grpc.protos import grpc_pb2, grpc_pb2_grpc

    subprocess.run(
        [*compose, "run", "--rm", "pipeline_training"], cwd=root, check=True, timeout=90
    )
    assert (root / "model.pkl").is_file()
    subprocess.run([*compose, "up", "-d", "model_service"], cwd=root, check=True)
    address = subprocess.check_output(
        [*compose, "port", "model_service", "50051"], cwd=root, text=True
    ).strip()
    try:
        with grpc.insecure_channel(address) as channel:
            grpc.channel_ready_future(channel).result(timeout=45)
            stub = grpc_pb2_grpc.MLStub(channel)
            for value, expected in [(-1, 0), (1, 1)]:
                request = grpc_pb2.MLRequest()
                request.request.update({"features": [value]})
                result = stub.Predict(request, timeout=10)
                assert result.response["response"][0] == expected
    finally:
        subprocess.run([*compose, "logs", "model_service"], cwd=root)


@pytest.mark.skipif(
    not os.getenv("AIGEAR_TEST_WHEEL"), reason="opt-in wheel and container test"
)
def test_wheel_to_grpc(tmp_path):
    wheel = Path(os.environ["AIGEAR_TEST_WHEEL"]).resolve(strict=True)
    with ZipFile(wheel) as archive:
        names = archive.namelist()
        assert not any(
            name.startswith("aigear/template/requirements_") for name in names
        )
        assert "aigear/template/uv_env/pyproject.toml" not in names
        for item in (
            "uv_env/pyproject.toml.j2",
            "uv_env/pl/pyproject.toml",
            "uv_env/ms/pyproject.toml",
            ".gitignore",
            "README.md",
        ):
            assert "aigear/template/" + item in names

    # Exercise explicit developer mode without uv on PATH.
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", "3.12", str(venv)], check=True)
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), str(wheel)], check=True
    )
    cli = scripts / ("aigear-init.exe" if os.name == "nt" else "aigear-init")
    env = {**os.environ, "PATH": str(scripts), "PYTHONPATH": "", "PYTHONUTF8": "1"}
    init = [str(cli), "--name", "demo", "--pipeline_versions", "custom_v1,v2", "--dev"]
    result = subprocess.run(
        init,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
    )
    assert (
        result.returncode == 0 and "Automatic locking skipped" in result.stdout
    ), result.stderr

    root = tmp_path / "demo"
    config = json.loads((root / "env.sample.json").read_text())
    config["aigear"]["gcp"]["bucket"]["on"] = False
    (root / "env.json").write_text(json.dumps(config))
    for file, code in STEPS.items():
        (root / "src/pipelines/custom_v1" / file).write_text(code)
    # Bind an ephemeral loopback port so parallel runs cannot collide.
    service = root / "docker-compose-ms.yml"
    service.write_text(service.read_text().replace("50051:50051", "127.0.0.1::50051"))
    (root / "wheels").mkdir()
    shutil.copyfile(wheel, root / "wheels" / wheel.name)
    with (root / "uv_env/pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write(f'\naigear = {{ path = "../wheels/{wheel.name}" }}\n')
    # Explicitly lock after supplying the wheel, then check repeat initialization.
    env["PATH"] = os.environ["PATH"]
    subprocess.run(["uv", "lock", "--project", "uv_env"], cwd=root, check=True)
    subprocess.run(init, cwd=tmp_path, env=env, check=True)
    assert (root / "uv_env/uv.lock").is_file()
    assert (root / "docker-compose-ms.yml").read_text().count("127.0.0.1::50051") == 1
    for role in ("pl", "ms"):
        docker = root / f"Dockerfile.{role}"
        docker.write_text(
            docker.read_text().replace(
                "COPY uv_env/", "COPY wheels/ /wheels/\nCOPY uv_env/"
            )
        )
    subprocess.run(
        [
            "uv",
            "add",
            "--project",
            "uv_env",
            "--no-sync",
            "numpy==2.4.2",
            "scikit-learn==1.8.0",
        ],
        cwd=root,
        check=True,
    )
    project = "agtest" + uuid4().hex[:10]
    compose = [
        "docker",
        "compose",
        "-p",
        project,
        "-f",
        "docker-compose-pl.yml",
        "-f",
        "docker-compose-ms.yml",
    ]
    try:
        subprocess.run([*compose, "build"], cwd=root, check=True)
        check_model(root, compose)
    finally:
        subprocess.run([*compose, "down", "--rmi", "local"], cwd=root, check=False)
