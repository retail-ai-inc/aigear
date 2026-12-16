"""Preflight checks for the generated uv workspace. uv owns dependency resolution."""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name


def validate_workspace(
    workspace: Path, *, require_lock=True, dockerfile: str = "", role: str = ""
) -> None:
    """Validate the shared project, both members and the selected image."""
    dockerfile = re.sub(r"(?m)^[ \t]*#.*$", "", dockerfile)
    image = re.search(r"(?im)^FROM\s+python:(\d+\.\d+\.\d+)\b", dockerfile)
    selected = {
        canonicalize_name(value)
        for value in re.findall(r"--package(?:=|\s+)([\w.-]+)", dockerfile)
    }
    for member in ("", "pl", "ms"):
        path = workspace / member / "pyproject.toml"
        try:
            with path.open("rb") as stream:
                data = tomllib.load(stream)
            project = data["project"]
            uv = data["tool"]["uv"]
            name = canonicalize_name(project["name"], validate=True)
            if not isinstance(project["requires-python"], str):
                raise ValueError("requires-python must be a version specifier string")
            constraint = SpecifierSet(project["requires-python"])
            if image and not constraint.contains(image[1]):
                raise ValueError(f"requires-python excludes image Python {image[1]}")
            if not member:
                common = name
                members = uv["workspace"]["members"]
                if not isinstance(members, list) or not {"pl", "ms"}.issubset(members):
                    raise ValueError("workspace members must include pl and ms")
                continue
            deps = {
                canonicalize_name(Requirement(dep).name)
                for dep in project["dependencies"]
            }
            sources = {
                canonicalize_name(key): spec for key, spec in uv["sources"].items()
            }
            if (
                common not in deps
                or sources.get(common, {}).get("workspace") is not True
            ):
                raise ValueError(f"expected a workspace dependency on {common}")
            if member == role and name not in selected:
                raise ValueError(f"Dockerfile.{role} must select --package {name}")
        except FileNotFoundError as exc:
            raise ValueError(f"Missing workspace file: {path}") from exc
        except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
            raise ValueError(f"Invalid workspace file {path}: {exc}") from exc

    if require_lock and not (workspace / "uv.lock").is_file():
        raise ValueError(
            f"Missing workspace file: {workspace / 'uv.lock'}. Run: uv lock --project uv_env"
        )
