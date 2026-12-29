from __future__ import annotations

from typing import Any
from datetime import datetime, timezone
import hashlib
import os

from aigear.common.logger import Logging
from aigear.common.run_log_context import RunLogContext

_fallback_logger = Logging(log_name=__name__).console_logging()

_MAX_ERROR_MESSAGE_LEN = 2048

_PROTECTED_PAYLOAD_KEYS = frozenset(
    {
        "log_source", "attempt_id", "event_id", "event_time", "runtime_schema_version",
        "owner_token", "worker_token", "step_attempt_token",
        "event",
        "message",
        "run_id",
        "run_started_at_utc",
        "pipeline_version",
        "step_name",
        "project_name",
    }
)


def _normalize_extra(extra: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(extra)
    if "error_message" in normalized and normalized["error_message"] is not None:
        from aigear.management.managed_io import sanitize
        message = sanitize(str(normalized["error_message"]))
        for name in ("AIGEAR_STEP_ATTEMPT_TOKEN", "AIGEAR_OWNER_TOKEN", "AIGEAR_WORKER_TOKEN"):
            if os.environ.get(name):
                message = message.replace(os.environ[name], "[redacted]")
        normalized["error_message"] = message[
            :_MAX_ERROR_MESSAGE_LEN
        ]
    if "error_type" in normalized and normalized["error_type"] is not None:
        normalized["error_type"] = str(normalized["error_type"])
    return normalized


def emit_lifecycle_log(
    event: str,
    ctx: RunLogContext,
    extra: dict[str, Any] | None = None,
) -> None:
    if not ctx.project_id:
        return
    from google.cloud import logging as gcp_logging

    payload = ctx.as_log_fields()
    key = "|".join([ctx.pipeline_version, ctx.run_id, ctx.step_name or "", ctx.attempt_id or "", event])
    payload.update(runtime_schema_version=2, event_id=hashlib.sha256(key.encode()).hexdigest(),
                   event_time=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    payload["event"] = event
    payload["message"] = event
    if extra:
        for key, value in _normalize_extra(extra).items():
            if key in _PROTECTED_PAYLOAD_KEYS:
                continue
            payload[key] = value

    severity = "ERROR" if event.endswith("_failed") else "INFO"
    try:
        client = gcp_logging.Client(project=ctx.project_id)
        cloud_logger = client.logger("aigear-task")
        cloud_logger.log_struct(payload, severity=severity)
    except Exception:
        _fallback_logger.warning("Lifecycle event could not be delivered (%s)", event)


def safe_event(event, ctx, extra=None):
    try:
        emit_lifecycle_log(event, ctx, extra)
    except Exception:
        # Observability is independent of the ownership protocol.
        pass


def run_event(manifest, event, **details):
    try:
        from aigear.common.config import AigearConfig, AppConfig
        config = AigearConfig.get_config()
        if not config.gcp.bucket.on:
            return
        run = manifest.execution
        ctx = RunLogContext(run.run_id, run.run_started_at.isoformat(), manifest.pipeline_version, "",
                            project_name=AppConfig.project_name(), project_id=config.gcp.gcp_project_id,
                            log_source="ml_pipeline")
        safe_event(event, ctx, dict(requested_steps=manifest.runtime.requested_steps,
                                    committed_steps=run.committed_steps, **details))
    except Exception:
        pass


def emit_step_result(ctx: RunLogContext, result: dict[str, Any]) -> None:
    emit_lifecycle_log("pipeline_step_result", ctx, extra={"result": result})
