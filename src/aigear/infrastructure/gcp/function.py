from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from aigear.common import run_sh
from aigear.common.constant import VENV_BASE_DIR
from aigear.common.logger import Logging

logger = Logging(log_name=__name__).console_logging()

# Must be >= Pub/Sub push ack deadline (see eventarc.PUSH_ACK_DEADLINE_SEC).
REQUEST_TIMEOUT_SEC = 300


class CloudFunction:
    def __init__(
        self,
        function_name,
        region,
        entry_point,
        topic_name,
        project_id,
        service_account,
        project_name: str | None = None,
    ):
        self.function_name = function_name
        self.region = region
        self.entry_point = entry_point
        self.topic_name = topic_name
        self.project_id = project_id
        self.service_account = service_account
        self.project_name = project_name or ""

    def _function_path(self):
        source_path = Path(__file__).resolve().parent / "function"
        destination_path = Path.cwd() / "cloud_function"
        destination_path.mkdir(parents=True, exist_ok=True)

        function_path_src = source_path / "index.js"
        function_file_dst = destination_path / "index.js"
        # Always rewrite rendered source so local cache does not keep stale config/code.
        content = Path(function_path_src).read_text(encoding="utf-8")
        content = (
            content.replace("{{PROJECTID}}", self.project_id)
            .replace("{{PROJECTNAME}}", self.project_name)
            .replace("{{REGION}}", self.region)
            .replace("{{TOPICSNAME}}", self.topic_name)
            .replace("{{VENVBASEDIR}}", VENV_BASE_DIR)
        )
        function_file_dst.write_text(content, encoding="utf-8")

        package_file_src = source_path / "package.json"
        package_file_dst = destination_path / "package.json"
        shutil.copy(package_file_src, package_file_dst)
        shutil.copy(source_path / "asset_protocol.js", destination_path / "asset_protocol.js")
        shutil.copy(source_path / "snapshot_protocol.js", destination_path / "snapshot_protocol.js")
        shutil.copy(source_path / "management_guard.py", destination_path / "management_guard.py")

        return destination_path.as_posix()

    def deploy(self):
        source_path = self._function_path()
        command = [
            "gcloud",
            "functions",
            "deploy",
            self.function_name,
            "--gen2",
            "--runtime=nodejs24",
            f"--region={self.region}",
            f"--entry-point={self.entry_point}",
            f"--source={source_path}",
            f"--project={self.project_id}",
            f"--service-account={self.service_account}",
            # Gen2 requires a trigger when creating a new function.
            "--trigger-http",
            f"--timeout={REQUEST_TIMEOUT_SEC}s",
            "--quiet",
            "--no-allow-unauthenticated",
        ]
        run_sh(command, timeout=600, check=True)

    def _ensure_request_timeout(self):
        run_sh(
            [
                "gcloud",
                "run",
                "services",
                "update",
                self.function_name,
                f"--region={self.region}",
                f"--project={self.project_id}",
                f"--timeout={REQUEST_TIMEOUT_SEC}",
                "--quiet",
            ],
            check=True,
        )
        logger.info(
            f"Cloud Function ({self.function_name}) request timeout "
            f"set to {REQUEST_TIMEOUT_SEC}s"
        )

    def ensure(self, invoker_sa_email: str):
        """Deploy if missing, then ensure run.invoker for the trigger identity."""
        if not self.describe():
            logger.info(
                f"Deploying Cloud Function ({self.function_name}) in {self.region}..."
            )
            self.deploy()
        else:
            self._ensure_request_timeout()
        self.add_permissions_to_cloud_function(sa_email=invoker_sa_email)

    def add_permissions_to_cloud_function(self, sa_email):
        command = [
            "gcloud",
            "run",
            "services",
            "add-iam-policy-binding",
            self.function_name,
            f"--region={self.region}",
            f"--member=serviceAccount:{sa_email}",
            "--role=roles/run.invoker",
            f"--project={self.project_id}",
        ]
        run_sh(command, check=True)
        logger.info(f"✅ run.invoker granted on {self.function_name}")

    def describe(self):
        command = [
            "gcloud",
            "run",
            "services",
            "describe",
            self.function_name,
            f"--region={self.region}",
            f"--project={self.project_id}",
        ]
        try:
            event = run_sh(command, check=True)
        except RuntimeError as exc:
            if "Cannot find service" in str(exc) or "NOT_FOUND" in str(exc):
                return False
            raise
        if not event.strip():
            raise RuntimeError("Empty Cloud Function describe output.")
        return True

    def list(self):
        command = [
            "gcloud",
            "run",
            "services",
            "list",
            f"--region={self.region}",
            f"--filter={self.function_name}",
            f"--project={self.project_id}",
        ]
        event = run_sh(command)
        logger.info(f"\n{event}")

    def delete(self, wait: bool = False):
        """Delete the Gen2 function, returning the CLI process when not waiting."""
        command = [
            "gcloud",
            "functions",
            "delete",
            self.function_name,
            "--gen2",
            f"--region={self.region}",
            f"--project={self.project_id}",
            "--quiet",
        ]
        if not wait:
            # functions delete has no --async flag. Resolve gcloud.cmd on Windows.
            command[0] = shutil.which("gcloud") or "gcloud"
            process = subprocess.Popen(command)
            logger.info(f"Started deletion process for Cloud Function '{self.function_name}'.")
            return process
        run_sh(command, check=True, timeout=600)
        logger.info(f"Cloud Function '{self.function_name}' deleted.")
