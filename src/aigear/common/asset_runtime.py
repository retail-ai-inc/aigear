"""Execution entry point for local commands and reserved cloud attempts."""
from __future__ import annotations

import os
import time
import hashlib
from contextlib import contextmanager
from pathlib import Path

from aigear.common.asset_context import RunOwnership
from aigear.db.bucket import LocalGCSMock, RealGCS
from aigear.db.local_bucket import LocalBucketReader
from aigear.management.asset_errors import ExecutionConflict
from aigear.management.asset_paths import local_asset_roots
from aigear.management.managed_io import cleanup_previous_outputs, commit_step, fail_step


def managed_worker():
    return any(key in os.environ for key in ("AIGEAR_RUN_ID", "AIGEAR_OWNER_TOKEN", "AIGEAR_STEP_ATTEMPT_TOKEN",
                                             "AIGEAR_WORKER_TOKEN"))


def training_bucket(config, pipeline_version, *, readonly=False):
    settings = config.gcp.bucket
    name = settings.train_bucket.bucket_name
    if settings.on:
        return RealGCS(config.gcp.gcp_project_id, name)
    backend = LocalBucketReader if readonly else LocalGCSMock
    return backend(config.gcp.gcp_project_id, local_asset_roots(Path.cwd(), name, pipeline_version))


def seal_run(bucket, manifest):
    from aigear.management.assets import Assets
    return Assets._from_bucket(manifest.pipeline_version, bucket)._seal_run(manifest)


@contextmanager
def workflow_step(pipeline_version, step_name, config, *, training_step="training", expected_steps=None):
    bucket = training_bucket(config, pipeline_version)
    ownership = RunOwnership(bucket, pipeline_version)
    cloud = managed_worker()
    try:
        if cloud:
            expected = {"AIGEAR_PIPELINE_VERSION": pipeline_version, "AIGEAR_STEP_NAME": step_name,
                        "AIGEAR_TRAIN_BUCKET": config.gcp.bucket.train_bucket.bucket_name}
            if any(os.environ.get(key) != value for key, value in expected.items()):
                raise ExecutionConflict("Cloud attempt environment does not match the workflow", phase="claim")
            if not all(os.environ.get(key) for key in ("AIGEAR_RUN_ID", "AIGEAR_OWNER_TOKEN", "AIGEAR_STEP_ATTEMPT_TOKEN")):
                raise ExecutionConflict("Incomplete worker credentials", phase="claim")
            manifest, _ = ownership.read()
            execution = manifest.execution
            if "AIGEAR_WORKER_TOKEN" in os.environ:
                raise ExecutionConflict("Worker identity must be generated at claim", phase="claim")
            if manifest.runtime and manifest.runtime.versions:
                version = manifest.runtime.versions.input_version
                if version and os.environ.get("AIGEAR_INPUT_VERSION") != version:
                    raise ExecutionConflict("Worker input version changed", phase="claim")
            if execution is None or execution.run_id != os.environ.get("AIGEAR_RUN_ID"):
                raise ExecutionConflict("Cloud run does not match workspace", phase="claim")
            owner = os.environ.get("AIGEAR_OWNER_TOKEN")
            attempt = os.environ.get("AIGEAR_STEP_ATTEMPT_TOKEN")
            run_id = execution.run_id
            # Successful message redelivery is a no-op only for this exact owner/attempt.
            ownership._owned(manifest, run_id, owner, step_name, attempt)
            if step_name in execution.committed_steps:
                yield False
                return
        else:
            from aigear.management.pipeline_runtime import acquire_local
            execution = acquire_local(ownership, [step_name], expected_steps or [step_name], "single", None,
                                      training_step=training_step)
            execution = ownership.prepare_step(execution.run_id, execution.owner_token, step_name)
            run_id, owner, attempt = execution.run_id, execution.owner_token, execution.step_attempt_token
        success = False
        try:
            plan = expected_steps
            if plan is None and not cloud:
                plan = [step_name]
            with _execute_step(ownership, run_id, owner, step_name, attempt, plan, config):
                yield True
            success = True
        finally:
            if not cloud and ownership.read()[0].pending_step is None:
                ownership.finalize(run_id, owner, step_name, attempt, succeeded=success,
                                   seal=lambda manifest: seal_run(bucket, manifest))
    finally:
        bucket.close()

@contextmanager
def _execute_step(ownership, run_id, owner, step, attempt, expected_steps, config):
    with ownership.claim(run_id, owner, step, attempt, expected_steps=expected_steps) as context:
        try:
            settings = getattr(getattr(config, "gcp", None), "bucket", None)
            train = getattr(settings, "train_bucket", None)
            context.retention_enabled = bool(getattr(settings, "on", False)
                                             and getattr(train, "trash_retention_days", 30) is not None)
            if context.retention_enabled:
                context.configured_keep_latest = getattr(train, "keep_latest", None)
                if context.keep_latest is None:
                    context.keep_latest = context.configured_keep_latest
            cleanup_previous_outputs(context)
            yield
            commit_step(context)
        except BaseException:
            fail_step(context)
            raise


def run_local_pipeline(pipeline_version, config, steps, execute, *, training_step="training", fingerprint=None, key=None,
                       expected_steps=None, replayable_steps=(), scope="full", versions=None):
    """Run the configured steps under a single workspace owner."""
    from aigear.management.pipeline_runtime import acquire_local

    if managed_worker():
        if len(steps) != 1 or key:
            raise ExecutionConflict("Worker requires a single reserved task", phase="claim")
        with workflow_step(pipeline_version, steps[0], config, training_step=training_step,
                           expected_steps=expected_steps) as claimed:
            if claimed:
                execute(steps[0])
        return "succeeded"
    bucket = training_bucket(config, pipeline_version)
    try:
        ownership = RunOwnership(bucket, pipeline_version)
        run = acquire_local(ownership, steps, expected_steps or steps, scope, fingerprint, key, replayable_steps, training_step, versions)
        if isinstance(run, str):
            return run
        execute_remaining(ownership, run, steps, execute, config)
        return "succeeded"
    finally:
        bucket.close()


def execute_remaining(ownership, run, steps, execute, config):
    for step in steps[len(run.committed_steps):]:
        attempt = ownership.prepare_step(run.run_id, run.owner_token, step)
        from .lifecycle_log import safe_event
        from .run_log_context import RunLogContext
        ctx = RunLogContext(run.run_id, run.run_started_at.isoformat(), ownership.pipeline_version, step,
                            project_id=getattr(ownership.bucket, "project_id", None)
                            if not isinstance(ownership.bucket, LocalGCSMock) and os.environ.get("AIGEAR_PROJECT_NAME") else None,
                            attempt_id=hashlib.sha256(attempt.step_attempt_token.encode()).hexdigest()[:12])
        succeeded = False
        started = None
        returned = False
        try:
            with _execute_step(ownership, run.run_id, run.owner_token, step,
                               attempt.step_attempt_token, run.expected_steps, config):
                started = time.monotonic()
                safe_event("pipeline_step_started", ctx)
                execute(step)
                returned = True
            succeeded = True
            safe_event("pipeline_step_finished", ctx, {"duration_ms": int((time.monotonic() - started) * 1000)})
        except Exception as exc:
            if started is not None:
                safe_event("pipeline_step_unconfirmed" if returned else "pipeline_step_failed", ctx,
                           dict(error_type=type(exc).__name__, error_message=str(exc), failure_layer="pipeline",
                                failure_stage="commit" if returned else "pipeline_step"))
            raise
        finally:
            if (not succeeded or step == steps[-1]) and ownership.read()[0].pending_step is None:
                ownership.finalize(run.run_id, run.owner_token, step, attempt.step_attempt_token,
                                   succeeded=succeeded, seal=lambda manifest: seal_run(ownership.bucket, manifest))
