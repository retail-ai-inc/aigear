import json
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from copy import deepcopy
from importlib.metadata import version
from pathlib import Path
from typing import List, Optional

from packaging.version import Version

from aigear.common.constant import DOCKERFILE_PIPELINE, DOCKERFILE_SERVICE
from aigear.workspace import validate_workspace

DEV_SOURCES = """
[tool.uv.sources]
# Paths are relative to this file. Adjust and uncomment ONE example.
# Local checkout (the directory containing Aigear's pyproject.toml)
# aigear = { path = "../../../aigear" }
# Local wheel (replace the filename with your build)
# aigear = { path = "../wheels/aigear-0.3.0-py3-none-any.whl" }
# For PyPI, leave both commented and pin a published version in dependencies.
# Then run `uv lock --project uv_env` from the project root.
"""


class Project:
    def __init__(
        self,
        name: str = "template_project",
        pipeline_versions: Optional[List[str]] = None,
        dev: bool = False,
    ):
        """
        Used to manage project related functions and information
        name: project name
        """
        self.name = name
        self._template_path = Path(__file__).resolve().parent / "template"
        self.dev = dev
        self.pipeline_versions = pipeline_versions or ["pipeline_version_1"]

    def init(self) -> bool:
        """Create missing files and lock a new workspace without installing packages."""
        for name in self.pipeline_versions:
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", name):
                print(
                    f"Invalid pipeline name: {name!r}. Use letters, digits, _ or - without a leading hyphen.",
                    file=sys.stderr,
                )
                return False
        root = Path.cwd() / self.name
        for directory in ("docs", "kms", "src/pipelines"):
            (root / directory).mkdir(parents=True, exist_ok=True)

        for filename in (
            ".gitignore",
            "README.md",
            "env.sample.json",
            "docker-compose-pl.yml",
            "docker-compose-ms.yml",
            DOCKERFILE_PIPELINE,
            DOCKERFILE_SERVICE,
            f"{DOCKERFILE_PIPELINE}.dockerignore",
            f"{DOCKERFILE_SERVICE}.dockerignore",
        ):
            self._copy_file(root, filename)
        self._copy_file(root, "cloudbuild.yaml", "cloudbuild/cloudbuild.yaml")

        workspace = root / "uv_env"
        if not (workspace / "pyproject.toml").exists():
            for relative in ("pl/pyproject.toml", "ms/pyproject.toml"):
                self._copy_file(root, f"uv_env/{relative}")
            self._copy_file(root, "uv_env/pyproject.toml.j2", "uv_env/pyproject.toml")

        for pipeline in self.pipeline_versions:
            for step in ("fetch_data", "preprocessing", "training", "model_service"):
                (root / "src/pipelines" / pipeline / step).mkdir(
                    parents=True, exist_ok=True
                )

        self._install_git_hooks(root)
        if self.dev:
            self._print_tree(root)
            print(
                "Project scaffold ready. Automatic locking skipped.\n"
                "1. Edit uv_env/pyproject.toml to use local source code, a wheel, "
                "or a compatible PyPI release. See README.md.\n"
                "2. From the project root, run: uv lock --project uv_env"
            )
            return True
        if not (workspace / "uv.lock").is_file():
            try:
                validate_workspace(workspace, require_lock=False)
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return False
            if not self._lock_workspace(root) or not (workspace / "uv.lock").is_file():
                print(
                    "Workspace needs a lock file before building. From the project root, "
                    "run: uv lock --project uv_env\n"
                    "For unpublished Aigear versions, select a published version or "
                    "configure a local wheel. See README.md.",
                    file=sys.stderr,
                )
                return False
            self._configure_training_command(root)
        self._print_tree(root)
        print(
            "Project scaffold ready. See README.md for dependency and build commands."
        )
        return True

    def _configure_training_command(self, root: Path) -> None:
        """The published 0.2.1 CLI requires an explicit step for each invocation."""
        with (root / "uv_env/uv.lock").open("rb") as stream:
            packages = tomllib.load(stream).get("package", [])
        if not any(
            pkg.get("name") == "aigear" and pkg.get("version") == "0.2.1"
            for pkg in packages
        ):
            return
        compose = root / "docker-compose-pl.yml"
        pipeline = self.pipeline_versions[0]
        original = (self._template_path / compose.name).read_text(encoding="utf-8")
        original = original.replace("pipeline_version_1", pipeline)
        if compose.read_text(encoding="utf-8") != original:
            return
        commands = " && ".join(
            f"/opt/venv/pl/bin/aigear-task workflow --version {pipeline} --step {step}"
            for step in ("fetch_data", "preprocessing", "training")
        )
        command = json.dumps(["sh", "-ec", commands])
        compose.write_text(
            re.sub(r"(?m)^    command: .*", f"    command: {command}", original),
            encoding="utf-8",
        )
        print("Locked Aigear 0.2.1. Compose will run each training step explicitly.")

    def _copy_file(self, root: Path, source: str, destination: str | None = None):
        target = root / (destination or source)
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        template = self._template_path / source
        if source == "env.sample.json":
            config = json.loads(template.read_text(encoding="utf-8"))
            config["project_name"] = root.resolve().name
            sample = config["pipelines"].pop("pipeline_version_1")
            for pipeline in self.pipeline_versions:
                settings = deepcopy(sample)
                slug = pipeline.lower().replace("_", "-")
                settings["scheduler"]["name"] = slug
                for step in settings.values():
                    if not isinstance(step, dict):
                        continue
                    for key in ("pipeline_step", "model_class_path"):
                        if key in step:
                            step[key] = step[key].replace(
                                ".pipeline_version_1.", f".{pipeline}."
                            )
                    if "resources" in step:
                        resources = step["resources"]
                        resources["vm_name"] = resources["vm_name"].replace(
                            "pipeline-version-1", slug
                        )
                config["pipelines"][pipeline] = settings
            target.write_text(json.dumps(config, indent=4) + "\n", encoding="utf-8")
        elif source.startswith("docker-compose-"):
            text = template.read_text(encoding="utf-8")
            target.write_text(
                text.replace("pipeline_version_1", self.pipeline_versions[0]),
                encoding="utf-8",
            )
        elif source == "uv_env/pyproject.toml.j2":
            text = template.read_text(encoding="utf-8")
            requirement = "aigear"
            if not self.dev:
                installed = Version(version("aigear"))
                if installed.is_prerelease or installed.local is not None:
                    print(
                        f"Local CLI version {installed}. Resolving a published Aigear release with uv."
                    )
                else:
                    requirement = f"aigear=={installed}"
            if self.dev:
                text = text.rstrip() + "\n" + DEV_SOURCES
            target.write_text(
                re.sub(r'"aigear==[^"]+"', f'"{requirement}"', text, count=1),
                encoding="utf-8",
            )
        else:
            shutil.copyfile(template, target)

    @staticmethod
    def _lock_workspace(root: Path) -> bool:
        uv = shutil.which("uv")
        if uv is None:
            print("Install uv to generate uv_env/uv.lock.", file=sys.stderr)
            return False
        try:
            subprocess.run([uv, "lock", "--project", "uv_env"], cwd=root, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"Dependency resolution failed: {exc}", file=sys.stderr)
            return False
        return True

    def _print_tree(self, path: Path, prefix=""):
        if path.is_dir():
            print(f"{prefix}{path.name}/")
            children = list(sorted(path.iterdir()))
            for i, child in enumerate(children):
                is_last = i == len(children) - 1
                self._print_tree(child, prefix + ("└── " if is_last else "├── "))
        else:
            print(f"{prefix}{path.name}")

    def _install_git_hooks(self, project_path: Path):
        """Copy pre-commit hook script into project_path/.git/hooks/."""
        git_hooks_dir = project_path / ".git" / "hooks"
        git_hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_dst = git_hooks_dir / "pre-commit"
        if hook_dst.exists():
            return
        content = (
            (self._template_path / "pre-commit").read_bytes().replace(b"\r\n", b"\n")
        )
        hook_dst.write_bytes(content)
        hook_dst.chmod(
            hook_dst.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
        )
        print(f"Installed git hook: {hook_dst}")
