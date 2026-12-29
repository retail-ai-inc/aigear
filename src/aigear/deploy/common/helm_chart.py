from __future__ import annotations

import json
import platform
from pathlib import Path
from string import Template

from aigear.common.config import AppConfig, get_project_name
from aigear.common.constant import ENV_LOCAL, VENV_BASE_DIR
from aigear.service.grpc.constant import DEFAULT_GRPC_PORT, isolated_health_port
from aigear.common.image import get_image_path
from aigear.common.logger import Logging

_TEMPLATE_PATH = Path(__file__).parent / "grpc_deployment.yaml.tpl"

logger = Logging(log_name=__name__).console_logging()


def _to_hostpath(path: Path) -> str:
    """Convert a local path to Kubernetes hostPath format.

    On Windows with Docker Desktop (WSL2), drives are mounted at
    /run/desktop/mnt/host/<drive>/... inside the node.
    """
    if platform.system() == "Windows":
        posix = path.as_posix()  # e.g. C:/Users/foo/asset
        if len(posix) >= 2 and posix[1] == ":":
            drive = posix[0].lower()
            rest = posix[2:]  # e.g. /Users/foo/asset
            return f"/run/desktop/mnt/host/{drive}{rest}"
    return path.as_posix()


def get_helm_path(
    pipeline_version: str = None,
    model_class_path: str = None,
    env: str = ENV_LOCAL,
) -> Path:
    if model_class_path is None and pipeline_version is not None:
        pipe_config = AppConfig.pipeline(pipeline_version)
        model_class_path = pipe_config.get("model_service", {}).get("model_class_path")

    project_path = Path.cwd()
    if model_class_path is None:
        helm_location = project_path
    else:
        indices = [i for i, c in enumerate(model_class_path) if c == "."]
        split_pos = indices[-2]
        helm_address = model_class_path[:split_pos]
        helm_location = helm_address.replace(".", "/")
        helm_location = project_path / helm_location

    helm_path = helm_location / f"grpc_deployment_{env}.yaml"
    return helm_path


def _create_helm_chart(
    helm_path,
    service_name,
    service_image,
    service_ports: str = DEFAULT_GRPC_PORT,
    replicas: int = 1,
    port: str = DEFAULT_GRPC_PORT,
    pipeline_version=None,
    model_class_path=None,
    env: str = ENV_LOCAL,
    venv: str = None,
    startup_module: str | None = None,
    health_port: int | None = None,
    service_type: str = "LoadBalancer",
    round_robin: bool = False,
):
    if pipeline_version is None or model_class_path is None:
        print(
            "The 'pipeline_version' and 'model_class_path' of 'create_helm_chart' is empty."
        )
        grpc_command = ""
    else:
        aigear_task = (
            f"{VENV_BASE_DIR}/{venv}/bin/aigear-task" if venv else "aigear-task"
        )
        grpc_command = (
            f'command: ["{aigear_task}", "grpc"]\n'
            f"        args:\n"
            f'          - "--version"\n'
            f'          - "{pipeline_version}"'
        )

    image_pull_policy = "Never" if env == ENV_LOCAL else "Always"

    asset_volume_mount = ""
    asset_volume = ""
    if env == ENV_LOCAL:
        asset_path = _to_hostpath(Path.cwd() / "asset")
        asset_volume_mount = (
            "\n        volumeMounts:\n"
            "        - name: asset-volume\n"
            "          mountPath: /ms/asset"
        )
        asset_volume = (
            f"\n      volumes:\n"
            f"      - name: asset-volume\n"
            f"        hostPath:\n"
            f"          path: {asset_path}\n"
            f"          type: DirectoryOrCreate"
        )

    if service_type not in ("ClusterIP", "LoadBalancer"):
        raise ValueError("Unsupported service type")
    probe_port = health_port or service_ports
    startup_check = f"grpc:\n            port: {probe_port}"
    if startup_module:
        if not all(part.isidentifier() for part in startup_module.split(".")):
            raise ValueError("Invalid startup probe module")
        python = f"{VENV_BASE_DIR}/{venv}/bin/python" if venv else "python"
        command = json.dumps([python, "-m", startup_module])
        startup_check = f"exec:\n            command: {command}"
    tpl = Template(_TEMPLATE_PATH.read_text(encoding="utf-8"))
    content = tpl.substitute(
        service_name=service_name,
        service_image=service_image,
        image_pull_policy=image_pull_policy,
        replicas=replicas,
        service_ports=service_ports,
        port=port,
        grpc_command=grpc_command,
        startup_check=startup_check,
        probe_port=probe_port,
        drain_seconds=45 if round_robin else 20,
        termination_grace=75 if round_robin else 45,
        service_type=service_type,
        asset_volume_mount=asset_volume_mount,
        asset_volume=asset_volume,
    )
    if not isinstance(round_robin, bool):
        raise ValueError("grpc.round_robin must be a boolean")
    if round_robin:
        discovery_name = f"{service_name}-rr"
        if len(discovery_name) > 63:
            raise ValueError("Round Robin Service name exceeds 63 characters")
        content += f"""
---
apiVersion: v1
kind: Service
metadata:
  name: {discovery_name}
spec:
  clusterIP: None
  publishNotReadyAddresses: false
  ports:
    - name: grpc
      port: {service_ports}
      targetPort: {service_ports}
      protocol: TCP
  selector:
    app: {service_name}
"""
    helm_path.write_text(content, encoding="utf-8")


def create_helm_file(
    pipeline_version: str,
    service_ports: str = None,
    replicas: int = None,
    port: str = None,
    env: str = ENV_LOCAL,
    force: bool = False,
) -> Path | None:
    if pipeline_version is None:
        logger.info(
            "The 'pipeline_version' is empty, don't know which service to deploy."
        )
        return None

    pipe_config = AppConfig.pipeline(pipeline_version)
    ms_config = pipe_config.get("model_service", {})
    model_class_path = ms_config.get("model_class_path")
    venv = ms_config.get("venv_ms")

    grpc = ms_config.get("grpc") or {}
    service_ports = service_ports or grpc.get("port") or DEFAULT_GRPC_PORT
    replicas = replicas if replicas is not None else 1
    port = port or DEFAULT_GRPC_PORT

    artifacts_image = get_image_path(is_service=True)
    service_name = pipeline_version.replace("_", "-")
    project_name = get_project_name().replace("_", "-")
    service_name = f"{project_name}-{service_name}-service"

    helm_path = get_helm_path(model_class_path=model_class_path, env=env)
    if helm_path.exists() and not force:
        logger.info(f"YAML already exists, skipping: {helm_path}")
        return helm_path
    _create_helm_chart(
        helm_path=helm_path,
        service_name=service_name,
        service_image=artifacts_image,
        service_ports=service_ports,
        replicas=replicas,
        port=port,
        pipeline_version=pipeline_version,
        model_class_path=model_class_path,
        env=env,
        venv=venv,
        startup_module=grpc.get("startup_probe_module") if env != ENV_LOCAL else None,
        health_port=isolated_health_port(grpc, service_ports),
        service_type=grpc.get("service_type", "LoadBalancer"),
        round_robin=grpc.get("round_robin", False),
    )
    return helm_path
