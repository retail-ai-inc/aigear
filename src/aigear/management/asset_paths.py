"""Path contracts. These helpers never create directories or write storage."""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from aigear.management.asset_errors import InvalidAssetPath

MANIFEST_NAME = "manifest.json"
RESERVED_PREFIXES = frozenset({"running", "assets", "trash", "backup", "_aigear"})
ARTIFACT_CATEGORIES = frozenset({"dataset", "feature", "training"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?\Z", re.I)


def relative_path(value: str) -> str:
    """Validate an object key and normalize only trailing forward slashes.

    Windows aliases are rejected on every platform so a cloud object always has
    an unambiguous representation in the local backend.
    """
    if not isinstance(value, str) or not value or value.startswith("/"):
        raise InvalidAssetPath("Expected a nonempty bucket-relative path")
    if any(ord(c) < 32 or ord(c) == 127 or c in '\\:*?<>|"' for c in value):
        raise InvalidAssetPath("Path contains a URL, drive, wildcard or unsafe character")
    value = value.rstrip("/")
    for part in value.split("/"):
        if not part or part in {".", ".."} or part.endswith((".", " ")) or _WINDOWS_DEVICE.fullmatch(part):
            raise InvalidAssetPath("Path contains an unsafe or ambiguous segment")
    return value


def identifier(value: str) -> str:
    """Validate pipeline/run IDs without changing the existing run ID algorithm."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise InvalidAssetPath("Expected a safe single-segment identifier")
    relative_path(value)
    if value.casefold() in RESERVED_PREFIXES | {MANIFEST_NAME}:
        raise InvalidAssetPath("Identifier conflicts with a reserved name")
    return value


def _member_path(value: str) -> str:
    value = relative_path(value)
    parts = value.split("/")
    if parts[0].casefold() in RESERVED_PREFIXES or any(p.casefold() == MANIFEST_NAME for p in parts):
        raise InvalidAssetPath("Path conflicts with a reserved prefix or manifest file")
    return value


def release_path(value: str) -> str:
    return _member_path(value)


def category_segment(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", identifier(value)):
        raise InvalidAssetPath("Expected a lowercase asset category")
    return value


def artifact_path(value: str) -> str:
    value = _member_path(value)
    parts = value.split("/")
    if len(parts) < 2:
        raise InvalidAssetPath("Artifact path must include a category and a file")
    category_segment(parts[0])
    return value


def validate_file_set(values: Iterable[str]) -> None:
    """Reject file/directory overlaps and aliases in a portable object set."""
    keys = set()
    for value in values:
        key = relative_path(value).casefold()
        if key in keys:
            raise InvalidAssetPath("Duplicate or case-aliased file paths")
        keys.add(key)
    for key in keys:
        parts = key.split("/")
        if any("/".join(parts[:i]) in keys for i in range(1, len(parts))):
            raise InvalidAssetPath("File paths overlap as a file and directory")


def utc_datetime(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Time must include a timezone")
    return value.astimezone(timezone.utc)


def snapshot_directory(run_id: str, run_started_at: datetime) -> str:
    started = utc_datetime(run_started_at)
    stamp = f"{started.year:04d}{started.month:02d}{started.day:02d}T{started.hour:02d}{started.minute:02d}{started.second:02d}{started.microsecond:06d}Z"
    return f"{identifier(run_id)}_{stamp}"


def workspace_prefix(pipeline_version: str) -> str:
    return f"running/{identifier(pipeline_version)}"


def snapshot_prefix(location: str, pipeline_version: str, run_id: str, run_started_at: datetime) -> str:
    if location not in {"assets", "trash"}:
        raise InvalidAssetPath("Snapshot location must be assets or trash")
    return f"{location}/{identifier(pipeline_version)}/{snapshot_directory(run_id, run_started_at)}"


def release_prefix(pipeline_version: str, path: Optional[str] = None, *, backup: bool = False) -> str:
    identifier(pipeline_version)
    target = release_path(pipeline_version if path is None else path)
    return f"backup/{target}" if backup else target


def manifest_key(prefix: str) -> str:
    return f"{relative_path(prefix)}/{MANIFEST_NAME}"


def resolve_under(root: Path, key: str) -> Path:
    """Resolve existing symlinks too; lexical containment alone is insufficient."""
    root = Path(root).resolve()
    target = root.joinpath(*relative_path(key).split("/")).resolve()
    if not target.is_relative_to(root) or target == root:
        raise InvalidAssetPath("Resolved path escapes its local root")
    return target


@dataclass(frozen=True)
class LocalAssetRoots:
    bucket: Path


def local_asset_roots(project_dir: Path, bucket_name: str, pipeline_version: str) -> LocalAssetRoots:
    project = Path(project_dir).resolve()
    identifier(pipeline_version)
    bucket = project / "asset" / identifier(bucket_name)
    if bucket.resolve() != bucket or bucket_name.casefold() in {"cache", "buckets"}:
        raise InvalidAssetPath("Local bucket escapes managed namespaces")
    if not bucket.exists() and (any((bucket.parent / old / bucket_name).exists() for old in ("buckets", "cache"))
                                or (bucket.parent / "buckets/.aigear-local").exists()):
        warnings.warn("Legacy assets detected. Retrain or migrate verified snapshots before switching.", stacklevel=2)
    return LocalAssetRoots(bucket)


def local_member(root: Path, key: str) -> Path:
    parts = relative_path(key).split("/")
    if parts[0] == "running":
        parts = parts[1:]
    elif parts[0] == "assets" and len(parts) >= 3:
        run_id, _, stamp = parts[2].rpartition("_")
        try:
            started = datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise InvalidAssetPath("Invalid snapshot directory") from exc
        if snapshot_directory(run_id, started) != parts[2]:
            raise InvalidAssetPath("Noncanonical snapshot directory")
        parts[2] = identifier(run_id)
    target = resolve_under(root, "/".join(parts))
    if target != root.joinpath(*parts) or (target.is_file() and target.stat().st_nlink > 1):
        raise InvalidAssetPath("Linked asset paths are not allowed")
    return target
