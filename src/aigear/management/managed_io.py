"""Managed write intents, lineage and step commit/cleanup helpers."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from aigear.common.asset_context import active_context
from aigear.common.schema.bucket_schema import ObjectNotFound, PreconditionFailed
from aigear.management.asset_errors import ExecutionConflict, InvalidArtifact, OperationIncomplete
from aigear.management.asset_paths import validate_file_set, workspace_prefix
from aigear.management.artifact_validity import invalidate_downstream, valid_step
from aigear.management.manifest import ArtifactObject, ExternalInput, ManagedInput, PendingWrite, StepRecord


def sanitize(value):
    if value is None:
        return None
    def clean(match):
        parsed = urlsplit(match.group())
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1], parsed.path, '', ''))
    value = re.sub(r'[A-Za-z][A-Za-z0-9+.-]*://[^\s]+', clean, str(value))
    return re.sub(r'(?i)(token|password|secret|signature|credential|api_key)\s*[=:]\s*[^\s&]+', r'\1=[redacted]', value)


def record_input(name, *, uri=None, version=None):
    context = active_context()
    manifest, generation = context.current()
    source = ExternalInput(name=sanitize(name), uri=sanitize(uri), version=sanitize(version))
    plan = manifest.runtime
    if plan and plan.action == "resume":
        if not plan.versions or not source.version or plan.versions.sources.get(source.name) != source.version:
            raise ExecutionConflict("External input does not match pinned source", phase="input")
    if source not in manifest.pending_step.inputs:
        if manifest.pending_step.prepared_at:
            raise ExecutionConflict("Training inputs are frozen after registration")
        manifest.pending_step.inputs.append(source)
        context.ownership._write(manifest, generation, "input")


def prepare_write(context, path):
    manifest, generation = context.current()
    if manifest.pending_operation or manifest.pending_step.delivery_operation or manifest.pending_step.prepared_at:
        raise ExecutionConflict("A workspace operation is pending", phase="write")
    others = [o.path for name, step in manifest.steps.items() if name != context.step for o in step.outputs]
    validate_file_set([*others, path])
    owned = {o.path for o in manifest.steps.get(context.step, StepRecord(status="missing")).outputs}
    owned.update(o.path for o in manifest.pending_step.outputs)
    owned.update(w.path for w in manifest.pending_step.writes)
    validate_file_set([name for name in owned if name != path] + [path])
    validate_file_set([o.path for o in manifest.pending_step.outputs if o.path != path] + [path])
    key = f"{workspace_prefix(manifest.pipeline_version)}/{path}"
    try:
        meta = context.ownership.bucket.get_metadata(key)
        expected = meta.generation
        previous = next((o for o in manifest.pending_step.outputs if o.path == path), None)
        if previous is None:
            previous = next((o for o in manifest.steps.get(context.step, StepRecord(status="missing")).outputs if o.path == path), None)
        if previous is None or previous.generation != expected:
            raise ExecutionConflict("Destination is not an owned output version", phase="write")
    except ObjectNotFound:
        expected = "0"
    if any(write.path == path for write in manifest.pending_step.writes):
        raise OperationIncomplete("An earlier write requires reconciliation", phase="write")
    invalidate_downstream(manifest, context.step)
    intent = PendingWrite(path=path, expected_generation=expected, write_id=uuid4().hex)
    manifest.pending_step.writes_started = True
    manifest.pending_step.writes.append(intent)
    context.ownership._write(manifest, generation, "write-intent")
    return intent


def finish_write(context, intent, meta):
    manifest, generation = context.current()
    if intent not in manifest.pending_step.writes:
        raise ExecutionConflict("Write intent changed", phase="write")
    output = ArtifactObject(path=intent.path, generation=meta.generation, size=meta.size, crc32c=meta.crc32c)
    manifest.pending_step.outputs = [o for o in manifest.pending_step.outputs if o.path != intent.path] + [output]
    manifest.pending_step.writes.remove(intent)
    context.ownership._write(manifest, generation, "write-complete")


def reconcile_writes(bucket, manifest, *, preview=False):
    prefix = workspace_prefix(manifest.pipeline_version)
    for intent in list(manifest.pending_step.writes):
        try:
            meta = bucket.get_metadata(f"{prefix}/{intent.path}")
        except ObjectNotFound:
            if not preview and getattr(bucket, "managed", False) and intent.expected_generation == "0":
                bucket._discard_reservation(f"{prefix}/{intent.path}", intent.write_id)
            if intent.expected_generation != "0":
                raise OperationIncomplete("Prior output disappeared during write", phase="reconcile")
            continue
        if meta.metadata.get("aigear_write_id") == intent.write_id:
            output = ArtifactObject(path=intent.path, generation=meta.generation, size=meta.size, crc32c=meta.crc32c)
            manifest.pending_step.outputs = [o for o in manifest.pending_step.outputs if o.path != intent.path] + [output]
        elif meta.generation != intent.expected_generation:
            raise ExecutionConflict("Unrecognized output version after interrupted write", phase="reconcile")
    manifest.pending_step.writes.clear()


def _delete(bucket, key, generation):
    try:
        bucket.delete(key, if_generation_match=generation)
    except ObjectNotFound:
        pass
    except PreconditionFailed as exc:
        raise ExecutionConflict("Cleanup target changed", phase="cleanup", cause=exc) from exc


def cleanup_previous_outputs(context):
    manifest, generation = context.current()
    previous = manifest.steps.get(context.step)
    if previous is None or not previous.outputs:
        return
    from .lineage import drain
    from .manifest import ReferenceIntent, SnapshotInput
    active = [step for step in manifest.steps.values() if step.status == "succeeded"]
    invalidate_downstream(manifest, context.step)
    for step in active:
        if step.status == "stale":
            for edge in step.inputs:
                if isinstance(edge, SnapshotInput):
                    manifest.execution.reference_cleanup.append(ReferenceIntent(
                        version=edge.version, asset_id=edge.asset_id, holder="running/" + step.producer_step_revision))
    context.ownership._write(manifest, generation, "step-cleanup")
    if manifest.execution.reference_cleanup:
        drain(context.ownership)
    prefix = workspace_prefix(manifest.pipeline_version)
    for output in previous.outputs:
        _delete(context.ownership.bucket, f"{prefix}/{output.path}", output.generation)


def _prepare_step(context):
    manifest, generation = context.current()
    if manifest.pending_operation is not None:
        raise OperationIncomplete("A workspace operation must finish before step commit", phase="commit")
    pending = manifest.pending_step
    plan = manifest.runtime
    if plan.action == "resume" and plan.versions:
        required = plan.versions.required_inputs.get(context.step, [])
        observed = {item.name for item in pending.inputs if isinstance(item, ExternalInput)
                    and item.version and item.version == plan.versions.sources.get(item.name)}
        if not set(required).issubset(observed):
            raise ExecutionConflict("Required external input was not confirmed", phase="input")
    if pending.writes:
        raise OperationIncomplete("Upload every requested output before committing", phase="commit")
    from aigear.management.asset_operations import verify_object
    bucket = context.ownership.bucket
    prefix = workspace_prefix(manifest.pipeline_version)
    for output in pending.outputs:
        key = f"{prefix}/{output.path}"
        verify_object(bucket, key, output)
        if getattr(bucket, "managed", False):
            bucket._verify_file(key, output)
    from .manifest import SnapshotInput
    from .lineage import validate_edge
    for source in pending.inputs:
        if isinstance(source, SnapshotInput):
            validate_edge(bucket, source)
        if isinstance(source, ManagedInput):
            producer = valid_step(manifest, source.step_name, context.ownership.bucket, workspace_prefix(manifest.pipeline_version))
            output = next((o for o in producer.outputs if o.path == source.artifact), None)
            if (producer.producer_run_id, producer.producer_step_revision) != (source.run_id, source.step_revision) or output is None or output.generation != source.observed_object.generation:
                raise InvalidArtifact("Input changed before step commit", phase="commit")
    previous = manifest.steps.get(context.step)
    if not pending.outputs and (context.step == manifest.execution.training_step or (previous and previous.outputs)):
        raise InvalidArtifact("An artifact step cannot commit zero outputs", phase="commit")
    if pending.prepared_at:
        return
    invalidate_downstream(manifest, context.step)
    if pending.outputs:
        pending.prepared_at = datetime.now(timezone.utc)
        pending.production_revision = uuid4().hex
    # Persist invalidity and verified versions before deleting historical files.
    context.ownership._write(manifest, generation, "commit-preparing")
    if previous:
        retained = {o.path for o in pending.outputs}
        for output in previous.outputs:
            if output.path not in retained:
                _delete(context.ownership.bucket, f"{workspace_prefix(manifest.pipeline_version)}/{output.path}", output.generation)


def _production(pending):
    return StepRecord(status="succeeded", producer_run_id=pending.run_id,
                      producer_step_revision=pending.production_revision, completed_at=pending.prepared_at,
                      inputs=pending.inputs, outputs=pending.outputs)


def training_source(context):
    """Freeze verified outputs without acknowledging the worker before publication."""
    _prepare_step(context)
    original, generation = context.current()
    source = original.model_copy(deep=True)
    source.steps[context.step] = _production(source.pending_step)
    source.pending_step = None
    source.execution.status = "waiting"
    source.execution.worker_token = None
    source.execution.output_steps.append(context.step)
    source.execution.committed_steps.append(context.step)
    return original, generation, source


def commit_step(context):
    from .lineage import protect
    _prepare_step(context)
    bucket = context.ownership.bucket

    def update(current):
        if current.pending_step.writes:
            raise OperationIncomplete("Unfinished writes prevent commit", phase="commit")
        if current.pending_step.outputs:
            current.steps[context.step] = _production(current.pending_step)
            protect(bucket, [current.steps[context.step]])
    return context.commit(update)


def fail_step(context):
    current, generation = context.current()
    if current.pending_operation and current.pending_operation.kind == "register":
        current.execution.terminal_status = "failed"
        return context.ownership._write(current, generation, "operation-failed")
    reconcile_writes(context.ownership.bucket, current)
    context.ownership._write(current, generation, "cleanup-preparing")

    def cleanup(manifest):
        cleanup_failed_step(context.ownership.bucket, manifest)

    return context.fail(cleanup)


def cleanup_failed_step(bucket, manifest):
    step = manifest.pending_step.step_name
    prefix = workspace_prefix(manifest.pipeline_version)
    for output in manifest.pending_step.outputs:
        _delete(bucket, f"{prefix}/{output.path}", output.generation)
    invalidate_downstream(manifest, step)
    previous = manifest.steps.get(step)
    if previous:
        previous.status = "failed"
    else:
        manifest.steps[step] = StepRecord(status="failed")
