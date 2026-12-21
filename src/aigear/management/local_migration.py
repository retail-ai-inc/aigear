"""Explicit offline import of one version from the 0.3.0 local store."""
from contextlib import closing
from pathlib import Path
import re

from aigear.db.local_bucket import LocalBucketReader, LocalGCSMock, _transactions
from aigear.db.storage_common import MANIFEST_LIMIT, crc32c
from aigear.management.asset_errors import IntegrityError, OperationIncomplete, SnapshotConflict
from aigear.management.asset_paths import (
    identifier, local_asset_roots, manifest_key, resolve_under, snapshot_prefix, workspace_prefix,
)
from aigear.management.manifest import SnapshotManifest, WorkspaceManifest


def migrate_local_assets(bucket_name: str, pipeline_version: str, *, project_dir=None):
    """Copy committed files and snapshots with their original generation and lineage.

    Stop old writers first. The old database and payloads must still be mounted
    at their original path. No cache, untracked files or trash are imported.
    """
    project = Path(project_dir or Path.cwd()).resolve()
    version = identifier(pipeline_version)
    roots = local_asset_roots(project, bucket_name, version)
    old = project / "asset" / "buckets" / bucket_name
    if old.resolve() != old:
        raise IntegrityError("Linked legacy bucket", phase="migration")
    reader = LocalBucketReader(None, old)
    if not reader._database.exists() or any(reader._state.glob("*.pending.json")):
        raise OperationIncomplete("Open the original store and finish recovery first", phase="migration")
    workspace = workspace_prefix(version)
    records = {}

    def payload(row):
        if not re.fullmatch(r"[a-f0-9]{32}\.blob", row["payload"]):
            raise IntegrityError("Invalid legacy payload reference", phase="migration")
        return resolve_under(reader._state, row["payload"])

    with closing(reader._connect()) as source:
        source.execute("BEGIN")
        names = [manifest_key(workspace)]
        for row in source.execute("SELECT name FROM objects"):
            key = row["name"]
            if key.startswith(f"assets/{version}/") and key.endswith("/manifest.json"):
                names.append(key)
        for key in names:
            row = reader._row(source, key)
            file = payload(row)
            if file.stat().st_size != row["size"] or row["size"] > MANIFEST_LIMIT:
                raise IntegrityError("Invalid legacy manifest size", phase="migration")
            data = file.read_bytes()
            if crc32c(data) != row["crc32c"]:
                raise IntegrityError("Legacy manifest changed", phase="migration")
            if key == manifest_key(workspace):
                manifest = WorkspaceManifest.from_json(data)
                if (manifest.pending_step or manifest.reader_tokens or not manifest.execution
                        or manifest.execution.status != "succeeded"):
                    raise OperationIncomplete("A completed legacy run is required", phase="migration")
                prefix = workspace
            else:
                manifest = SnapshotManifest.from_json(data)
                prefix = snapshot_prefix("assets", version, manifest.run_id, manifest.run_started_at)
                if not manifest.committed or manifest.location != "assets":
                    raise OperationIncomplete("Finish legacy registration first", phase="migration")
            if manifest.pending_operation or manifest.pipeline_version != version or key != manifest_key(prefix):
                raise OperationIncomplete("Verify legacy identity and pending operations", phase="migration")
            records[key] = row, data
            for output in manifest.committed_files():
                name = f"{prefix}/{output.path}"
                member = reader._row(source, name)
                if (member["generation"], member["size"], member["crc32c"]) != (
                        output.generation, output.size, output.crc32c):
                    raise IntegrityError("Legacy membership mismatch", phase="migration")
                records[name] = member, payload(member)

        client = LocalGCSMock(None, roots)
        with _transactions(client) as transactions:
            tx = transactions[str(client._database)]
            for prefix in (workspace, f"assets/{version}"):
                root = client._member(prefix)
                if root.exists() and (not root.is_dir() or any(
                        p.is_symlink() or not p.is_dir() for p in root.rglob("*"))):
                    raise SnapshotConflict("Migration requires an unused destination", phase="migration")
            for key, (row, content) in records.items():
                if tx.execute("SELECT 1 FROM objects WHERE name=?", (key,)).fetchone():
                    raise SnapshotConflict("Destination already registered", phase="migration")
                if isinstance(content, Path):
                    target = client._member(key)
                    if target.exists():
                        raise SnapshotConflict("Existing file at destination", phase="migration")
                    tx.install(key, content, row["size"], row["crc32c"])
                    content = ""
                tx.execute("INSERT INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (key, row["generation"], row["metageneration"], row["size"], row["crc32c"],
                            row["custom_time"], row["metadata"], row["content_type"], content))
                tx.execute("UPDATE bucket SET sequence=max(sequence, ?)", (int(row["generation"]),))
    return len(names) - 1
