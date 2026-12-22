"""Resolve only fixed objects. Local absolute paths never enter a plan."""

import base64
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
import re
import stat
import google_crc32c
from aigear.db.bucket import RealGCS
from .asset_paths import relative_path, release_path, validate_file_set, workspace_prefix
from .artifact_validity import valid_step
from .asset_errors import InvalidArtifact, SnapshotConflict, SnapshotNotFound
from .manifest import ObjectVersion, ReleaseFile
from .release_plan import Candidate, Origin


def overlap(a, b):
    a, b = a.casefold() + "/", b.casefold() + "/"
    return a.startswith(b) or b.startswith(a)


def parse(value):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("Expected a path or GCS URI")
    if isinstance(value, str) and value.startswith("gs://"):
        name, _, key = value[5:].partition("/")
        if (
            not re.fullmatch("[a-z0-9][a-z0-9_.-]*", name)
            or any(c in key for c in "#[]")
            or key.endswith("//")
            or key == "/"
        ):
            raise ValueError("Invalid GCS URI")
        return name, relative_path(key)
    if (
        "://" in str(value)
        or (not Path(value).drive and re.match(r"^[a-zA-Z][\w+.-]*:", str(value)))
        or ".." in Path(value).parts
    ):
        raise ValueError("Unsupported URI")
    return None, Path(value).absolute()


def check_source(source):
    if isinstance(source, Mapping):
        if not source:
            raise ValueError("Empty mapping")
        for k, v in source.items():
            if release_path(k) != k or str(v).endswith("/"):
                raise ValueError("Expected single files")
            parse(v)
        validate_file_set(source)
        return "mapping"
    return "gcs" if parse(source)[0] else "local"


def regular(path):
    for p in (*path.parents, path):
        mode = p.lstat()
        if (
            stat.S_ISLNK(mode.st_mode)
            or getattr(mode, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Links are forbidden")
    if stat.S_ISDIR(mode.st_mode):
        return False
    if not stat.S_ISREG(mode.st_mode):
        raise ValueError("Expected ordinary files")
    return True


def logical_path(path):
    """Keep project-relative identity portable without publishing an absolute path."""
    if path.is_relative_to(Path.cwd()):
        return path.relative_to(Path.cwd()).as_posix()
    # Outside the project retain an opaque logical directory identity. Never
    # persist the home directory, host name or a Windows drive letter.
    try:
        directory = path.parent.relative_to(Path.cwd(), walk_up=True)
    except ValueError:  # Different Windows drives.
        directory = path.parent.relative_to(path.anchor)
    label = sha256(directory.as_posix().encode()).hexdigest()
    return f"external/{label}/{path.name}"


def local(path, key, target):
    if not regular(path):
        raise ValueError("Expected file")
    h = sha256()
    crc = google_crc32c.Checksum()
    size = 0
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)
            crc.update(block)
            size += len(block)
    return Candidate(
        path=target,
        size=size,
        crc32c=base64.b64encode(crc.digest()).decode(),
        source=Origin(kind="local", key=key, sha256=h.hexdigest()),
    )


class Sources:
    def __init__(self, manager):
        self.manager = manager
        self.assets = manager.assets
        self.local_paths = {}
        self.clients = {}

    def client(self, name):
        if name == self.manager.bucket.bucket_name:
            return self.manager.bucket
        if name == self.assets.bucket_name:
            return self.assets._bucket
        if name not in self.clients:
            self.clients[name] = RealGCS(self.assets.project_id, name)
        return self.clients[name]

    def external(self, value, target=None):
        if isinstance(value, Mapping):
            for name, item in value.items():
                yield from self.external(item, name)
            return
        name, path = parse(value)
        if name:
            if overlap(path, "_aigear") or (
                name == self.manager.bucket.bucket_name
                and any(overlap(path, p) for p in (self.manager.prefix, "backup"))
            ):
                raise ValueError("Overlapping release source")
            client = self.client(name)
            prefix = path + "/" if str(value).endswith("/") else None
            for meta in (client.list_metadata(prefix) if prefix else [client.get_metadata(path)]):
                key = meta.name
                if not key or key.endswith("/") or (prefix and not key.startswith(prefix)):
                    raise ValueError("Invalid object under prefix")
                dest = target or (key.removeprefix(prefix) if prefix else key.rsplit("/", 1)[-1])
                yield Candidate(
                    path=dest,
                    size=meta.size,
                    crc32c=meta.crc32c,
                    source=Origin(kind="gcs", bucket=name, key=key, generation=meta.generation),
                )
            return
        if regular(path):
            dest = target or path.name
            self.local_paths[dest] = path
            yield local(path, logical_path(path), dest)
        elif target:
            raise ValueError("Mapping requires files")
        else:

            def walk(folder):
                for child in folder.iterdir():
                    if regular(child):
                        dest = child.relative_to(path).as_posix()
                        self.local_paths[dest] = child
                        yield local(child, logical_path(child), dest)
                    else:
                        yield from walk(child)

            yield from walk(path)

    def managed(self, snapshot_id, primary, extras):
        a = self.assets
        if snapshot_id:
            from .registration import Registration

            matches = [item for item in a._logical_snapshots() if item[1].run_id == snapshot_id]
            if len(matches) != 1:
                raise SnapshotNotFound("Snapshot unavailable")
            meta, m, pending = matches[0]
            if pending or not m.committed or not m.sealed or m.location != "assets":
                raise SnapshotConflict("Unavailable snapshot")
            Registration(a, snapshot_id).load(m)
            prefix = meta.name.rsplit("/", 1)[0]
            version = meta.generation
            for step in m.included_steps:
                valid_step(m, step, a._bucket, prefix)
        else:
            m, generation = a._ownership().read()
            if m.pending_operation:
                raise SnapshotConflict("Pending workspace operation")
            journal = getattr(self.manager, "record", None)
            if journal and m.reader_tokens == [journal.operation_id]:
                generation = journal.plan.files[0].source.manifest_generation
                m.reader_tokens.clear()
            self.manager._idle(m)
            prefix = workspace_prefix(a.pipeline_version)
            version = generation
        selected = set()
        for name, step in m.steps.items():
            for f in step.outputs:
                if not f.path.startswith(primary + "/") and f.path not in extras:
                    continue
                valid_step(m, name, a._bucket, prefix)
                selected.add(f.path)
                dest = f.path.rsplit("/", 1)[-1]
                key = prefix + "/" + f.path
                producer = ReleaseFile(
                    path=dest,
                    size=f.size,
                    crc32c=f.crc32c,
                    generation=f.generation,
                    source_path=f.path,
                    source_object=ObjectVersion(key=key, generation=f.generation),
                    step_name=name,
                    inputs=step.inputs,
                    producer_run_id=step.producer_run_id,
                    producer_step_revision=step.producer_step_revision,
                )
                yield Candidate(
                    path=dest,
                    size=f.size,
                    crc32c=f.crc32c,
                    source=Origin(
                        kind="snapshot" if snapshot_id else "workspace",
                        bucket=a.bucket_name,
                        key=key,
                        generation=f.generation,
                        snapshot_id=snapshot_id,
                        manifest_generation=version,
                        producer=producer.model_dump_json(),
                    ),
                )
        if set(extras) - selected or not any(p.startswith(primary + "/") for p in selected):
            raise InvalidArtifact("Missing primary or extra file")
