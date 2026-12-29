"""Snapshot selection and generation-fenced reference ownership."""
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from uuid import uuid4

from aigear.common.asset_context import active_context
from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed, VersionMismatch
from aigear.db.storage_common import file_digest
from .asset_errors import InvalidArtifact, SnapshotConflict, SnapshotNotFound
from .asset_paths import identifier, resolve_under
from .manifest import ObjectVersion, SnapshotInput, ReferenceIntent
from .registration import Registration


def reference_key(version, run):
    return f"runtime/references/{identifier(version)}/{identifier(run)}.json"


def reference(bucket, version, run, *, add=None, remove=None, transition=None, create=False):
    key = reference_key(version, run)
    for _ in range(8):
        try:
            meta = bucket.get_metadata(key)
            generation = meta.generation
            state = json.loads(bucket.read_bytes(key, generation=generation))
        except VersionMismatch:
            continue
        except ObjectNotFound:
            if not create:
                raise SnapshotConflict("Missing reference state")
            generation = "0"
            state = {"status": "assets", "holders": []}
        if (not isinstance(state, dict) or set(state) != {"status", "holders"}
                or state["status"] not in {"assets", "trash", "purging"}
                or not isinstance(state["holders"], list)
                or not all(isinstance(h, str) and h for h in state["holders"])
                or state["holders"] != sorted(set(state["holders"]))):
            raise SnapshotConflict("Invalid reference state")
        holders = set(state["holders"])
        status = state["status"]
        if add:
            if status != "assets":
                raise SnapshotConflict("Source is retiring")
            holders.add(add)
        if remove:
            holders.discard(remove)
        if transition:
            before, after = transition
            if holders or status not in (before, after):
                raise SnapshotConflict("Snapshot is protected or unavailable")
            status = after
        updated = {"status": status, "holders": sorted(holders)}
        if updated == state and generation != "0":
            return state
        try:
            bucket.write_json(key, updated, if_generation_match=generation)
            return updated
        except PreconditionFailed:
            continue
    raise SnapshotConflict("Concurrent reference update")


def protect(bucket, records, holder=None, *, release=False):
    edges = {(edge.version, edge.asset_id, holder or f"running/{record.producer_step_revision}")
             for record in records for edge in record.inputs if isinstance(edge, SnapshotInput)}
    for version, run, token in sorted(edges):
        reference(bucket, version, run, **{"remove" if release else "add": token})


def check_protection(bucket, snapshot):
    state = reference(bucket, snapshot.pipeline_version, snapshot.run_id)
    if state["status"] != "assets":
        raise SnapshotConflict("Unavailable snapshot")
    token = f"snapshot/{snapshot.pipeline_version}/{snapshot.run_id}"
    dependencies = {(edge.version, edge.asset_id) for step in snapshot.steps.values()
                    for edge in step.inputs if isinstance(edge, SnapshotInput)}
    for version, run in dependencies:
        protection = reference(bucket, version, run)
        if protection["status"] != "assets" or token not in protection["holders"]:
            raise SnapshotConflict("Unprotected historical source")


def drain(owner):
    """Repeatable after commit or a confirmed stop, including a lost CAS response."""
    manifest, generation = owner.read()
    run = manifest.execution
    if not run or not run.reference_cleanup:
        return
    for intent in run.reference_cleanup:
        reference(owner.bucket, intent.version, intent.asset_id, remove=intent.holder)
    run.reference_cleanup.clear()
    owner._write(manifest, generation, "release-references")


def queue_cleanup(manifest, *, failed=False):
    pending = manifest.pending_step
    run = manifest.execution
    run.reference_cleanup.extend(pending.reference_intents)
    if failed and pending.production_revision:
        for edge in pending.inputs:
            if isinstance(edge, SnapshotInput):
                run.reference_cleanup.append(ReferenceIntent(version=edge.version, asset_id=edge.asset_id,
                    holder="running/" + pending.production_revision))
    if pending.delivery_operation:
        run.delivery_operations[pending.step_name] = pending.delivery_operation


class Selection:
    def __init__(self):
        self.lock = RLock()
        self.defaults = {}
        self.cache = {}
        self.resources = ExitStack()
        self.token = "reader/" + uuid4().hex

    def close(self):
        self.resources.close()
        self.defaults.clear()
        self.cache.clear()


def select(manager, version, asset_id, *, preview=False):
    from .assets import Assets
    manager._ownership()
    version = manager.pipeline_version if version is None else identifier(version)
    context = active_context(required=False)
    choices = context.selection if context else manager.selection
    bucket = manager._bucket
    source = Assets._from_bucket(version, bucket)
    with choices.lock:
        default = asset_id is None
        key = (manager.project_id, manager.bucket_name, version)
        if default:
            asset_id = choices.defaults.get(key)
            if not asset_id and context:
                asset_id = context.current()[0].execution.retry_defaults.get(version)
        if asset_id is not None:
            identifier(asset_id)
        cache_key = (*key, asset_id)
        if cache_key in choices.cache:
            entry = choices.cache[cache_key]
            if bucket.get_metadata(entry[0].name).generation != entry[0].generation:
                raise SnapshotConflict("Selected snapshot changed")
            return entry
        available = [row for row in source._logical_snapshots()
                     if row[1].location == "assets" and row[1].committed and row[1].sealed and not row[2]
                     and (asset_id is None or row[1].run_id == asset_id)]
        if not available:
            raise SnapshotNotFound("No available snapshot")
        meta, snapshot, _ = max(available, key=lambda row: (row[1].sealed_at or row[1].registered_at, row[1].run_id))
        run = snapshot.run_id
        data = Registration(source, run).load(snapshot)
        if not preview:
            holder = f"attempt/{context.run_id}/{context.step}/{context.attempt}" if context else choices.token
            if context:
                current, generation = context.current()
                intent = ReferenceIntent(version=version, asset_id=run, holder=holder)
                new_intent = intent not in current.pending_step.reference_intents
                if new_intent:
                    current.pending_step.reference_intents.append(intent)
                # Persist default selection before the first reference or download can fail.
                if default or new_intent:
                    if default and current.execution.retry_defaults.setdefault(version, run) != run:
                        raise SnapshotConflict("Default snapshot changed during attempt")
                    context.ownership._write(current, generation, "reference-intent")
            reference(bucket, version, run, add=holder)
            if not context:
                choices.resources.callback(reference, bucket, version, run, remove=holder)
        if bucket.get_metadata(meta.name).generation != meta.generation:
            raise SnapshotConflict("Snapshot changed during selection")
        entry = meta, snapshot, source._info(snapshot).model_copy(update=data)
        if not preview:
            choices.cache[(*key, run)] = entry
        if default:
            choices.defaults[key] = run
        return entry


def members(bucket, meta, snapshot):
    """Yield owned outputs and associated outputs, once per physical production."""
    seen = set()
    for name, step in snapshot.steps.items():
        yield snapshot, meta.generation, meta.name.rsplit("/", 1)[0], name, step, True
        for edge in step.inputs:
            if not isinstance(edge, SnapshotInput):
                continue
            key = (edge.physical_version, edge.physical_asset_id, edge.producer_step_revision)
            if key in seen:
                continue
            seen.add(key)
            origin, producer = validate_edge(bucket, edge)
            yield (origin, edge.physical_generation, edge.observed_object.key.removesuffix("/" + edge.artifact),
                   edge.step_name, producer, False)


def download(scope, path, version, asset_id):
    context = scope._context(required=False)
    manager = scope.manager
    meta, snapshot, _ = select(manager, version, asset_id)
    matches = [(owner, generation, directory, name, step, output)
               for owner, generation, directory, name, step, _ in members(manager._bucket, meta, snapshot)
               for output in step.outputs if output.path == path]
    if len(matches) != 1:
        raise InvalidArtifact("Missing or ambiguous snapshot member")
    owner, generation, directory, name, step, output = matches[0]
    key = directory + "/" + path
    resources = context.resources if context else manager.selection.resources
    root = Path(resources.enter_context(TemporaryDirectory()))
    target = resolve_under(root, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    manager._bucket.download(key, target, generation=output.generation)
    if file_digest(target) != (output.size, output.crc32c):
        raise InvalidArtifact("Snapshot checksum mismatch")
    edge = SnapshotInput(physical_version=owner.pipeline_version, physical_asset_id=owner.run_id,
                         physical_generation=generation, root_key=meta.name, version=snapshot.pipeline_version, asset_id=snapshot.run_id,
                         manifest_generation=meta.generation, step_name=name, artifact=path,
                         observed_object=ObjectVersion(key=key, generation=output.generation),
                         size=output.size, crc32c=output.crc32c, default_selection=asset_id is None,
                         producer_run_id=step.producer_run_id, producer_step_revision=step.producer_step_revision)
    scope._record(context, edge)
    return target


def validate_edge(bucket, edge):
    from .manifest import SnapshotManifest
    from .asset_paths import snapshot_prefix
    prefix = edge.observed_object.key.removesuffix("/" + edge.artifact)
    key = prefix + "/manifest.json"
    if bucket.get_metadata(edge.root_key).generation != edge.manifest_generation:
        raise InvalidArtifact("Selected root changed")
    if bucket.get_metadata(key).generation != edge.physical_generation:
        raise InvalidArtifact("Historical manifest changed")
    snapshot = SnapshotManifest.from_json(bucket.read_bytes(key, generation=edge.physical_generation))
    record = snapshot.steps.get(edge.step_name)
    if (not snapshot.sealed or not snapshot.committed or snapshot.pending_operation or not record
            or snapshot.location != "assets" or snapshot.pipeline_version != edge.physical_version
            or snapshot.run_id != edge.physical_asset_id
            or prefix != snapshot_prefix("assets", edge.physical_version, edge.physical_asset_id, snapshot.run_started_at)
            or (record.producer_run_id, record.producer_step_revision)
            != (edge.producer_run_id, edge.producer_step_revision)):
        raise InvalidArtifact("Historical production changed")
    member = next((item for item in record.outputs if item.path == edge.artifact), None)
    meta = bucket.get_metadata(edge.observed_object.key)
    expected = edge.observed_object.generation, edge.size, edge.crc32c
    if not member or (member.generation, member.size, member.crc32c) != expected or (
            meta.generation, meta.size, meta.crc32c) != expected:
        raise InvalidArtifact("Historical object changed")
    return snapshot, record


def trace(bucket, meta, snapshot):
    """Walk direct edges once per production, preserving intermediary roots."""
    from .manifest import SnapshotManifest, ManagedInput
    from .asset_paths import snapshot_prefix

    loaded = {(meta.name, meta.generation): snapshot}
    visiting, complete = set(), {}

    def visit(owner, name):
        step = owner.steps.get(name)
        if not step or step.status != "succeeded":
            raise InvalidArtifact("Missing production")
        key = (owner.pipeline_version, step.producer_run_id, name, step.producer_step_revision)
        if key in visiting:
            raise InvalidArtifact("Cyclic production lineage")
        if key in complete:
            return
        visiting.add(key)
        for edge in step.inputs:
            if isinstance(edge, ManagedInput):
                parent = owner.steps.get(edge.step_name)
                if not parent or (parent.producer_run_id, parent.producer_step_revision) != (edge.run_id, edge.step_revision):
                    raise InvalidArtifact("Running production mismatch")
                visit(owner, edge.step_name)
            elif isinstance(edge, SnapshotInput):
                fixed = edge.root_key, edge.manifest_generation
                if fixed not in loaded:
                    if bucket.get_metadata(edge.root_key).generation != edge.manifest_generation:
                        raise InvalidArtifact("Historical root generation changed")
                    loaded[fixed] = SnapshotManifest.from_json(bucket.read_bytes(
                        edge.root_key, generation=edge.manifest_generation))
                    check_protection(bucket, loaded[fixed])
                root = loaded[fixed]
                if (not root.sealed or not root.committed or root.pending_operation or root.location != "assets"
                        or root.pipeline_version != edge.version or root.run_id != edge.asset_id
                        or edge.root_key != snapshot_prefix("assets", edge.version, edge.asset_id,
                                                           root.run_started_at) + "/manifest.json"):
                    raise InvalidArtifact("Historical root mismatch")
                if (edge.version, edge.asset_id) == (edge.physical_version, edge.physical_asset_id):
                    parent = root.steps.get(edge.step_name)
                    if not parent or parent.producer_step_revision != edge.producer_step_revision:
                        raise InvalidArtifact("Historical production mismatch")
                    visit(root, edge.step_name)
                else:
                    links = [n for n, record in root.steps.items() if any(
                        isinstance(source, SnapshotInput)
                        and source.producer_step_revision == edge.producer_step_revision
                        and source.physical_version == edge.physical_version
                        and source.physical_asset_id == edge.physical_asset_id for source in record.inputs)]
                    if not links:
                        raise InvalidArtifact("Producer is outside the selected root")
                    for link in links:
                        visit(root, link)
        visiting.remove(key)
        complete[key] = dict(version=key[0], run_id=key[1], step=name, revision=key[3],
                             inputs=tuple(item.model_dump(mode="json") for item in step.inputs))
    for name in snapshot.steps:
        visit(snapshot, name)
    return tuple(complete.values())
