"""Best-effort maintenance after terminal success, never during a worker claim."""
import logging
import os
import time

from aigear.common.asset_context import RunOwnership
from aigear.common.schema.bucket_schema import ObjectNotFound
from aigear.management.asset_paths import manifest_key, snapshot_prefix
from aigear.management.asset_errors import ExecutionConflict
from aigear.management.assets import Assets
from aigear.management.manifest import SnapshotManifest

logger = logging.getLogger(__name__)


def _warn(version, run_id, exc):
    logger.warning("asset_auto_retire_failed", extra={
        "pipeline_version": version, "run_id": run_id, "error_type": type(exc).__name__,
    })


def retire_after_success(bucket, manifest, count=None):
    run = manifest.execution
    version = manifest.pipeline_version
    if (run.status != "succeeded" or run.training_step not in run.committed_steps
            or manifest.pending_operation or manifest.pending_step):
        return
    count = count if count is not None else run.keep_latest
    if count is None:
        return
    try:
        key = manifest_key(snapshot_prefix("assets", version, run.run_id, run.run_started_at))
        try:
            meta = bucket.get_metadata(key)
        except ObjectNotFound:
            return  # Registration can be a separate operation after training.
        snapshot = SnapshotManifest.from_json(bucket.read_bytes(key, generation=meta.generation))
        if (snapshot.run_id != run.run_id or snapshot.pipeline_version != version
                or not snapshot.committed or not snapshot.sealed or snapshot.pending_operation):
            return
        assets = Assets._from_bucket(version, bucket)
        assets._retirement_run_id = run.run_id
        assets.retire(count)
    except Exception as exc:
        _warn(version, run.run_id, exc)


def cloud_retire():
    """Final VM waits for the Cloud Function's terminal callback before retiring."""
    from aigear.common.config import AppConfig
    from aigear.common.asset_runtime import training_bucket
    version = os.environ["AIGEAR_PIPELINE_VERSION"]
    run_id = os.environ["AIGEAR_RUN_ID"]
    try:
        config = AppConfig.aigear()
        settings = config.gcp.bucket
        if (not settings.on or settings.train_bucket.trash_retention_days is None
                or settings.train_bucket.bucket_name != os.environ["AIGEAR_TRAIN_BUCKET"]):
            return
        bucket = training_bucket(config, version)
        try:
            owner = RunOwnership(bucket, version)
            for _ in range(30):
                try:
                    manifest, _ = owner.read()
                except ExecutionConflict:
                    # A callback can change generations between metadata and body reads.
                    time.sleep(2)
                    continue
                run = manifest.execution
                if (not run or run.run_id != run_id or run.owner_token != os.environ["AIGEAR_OWNER_TOKEN"]
                        or run.step_attempt_token != os.environ["AIGEAR_STEP_ATTEMPT_TOKEN"]
                        or run.current_step != os.environ["AIGEAR_STEP_NAME"] or run.keep_latest is None
                        or run.status == "failed"):
                    return
                if run.status == "succeeded":
                    retire_after_success(bucket, manifest)
                    return
                time.sleep(2)
            raise TimeoutError("Terminal callback pending")
        finally:
            bucket.close()
    except Exception as exc:
        _warn(version, run_id, exc)


if __name__ == "__main__":
    cloud_retire()
