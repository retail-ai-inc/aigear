from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from aigear.common.config import AigearConfig, PipelinesConfig
from aigear.deploy.gcp.logs_discovery_cache import load_logs_from_cache, save_logs_to_cache
from aigear.infrastructure.gcp.logging import read_logs

_RUN_ID_IN_TEXT = re.compile(r'"run_id"\s*:\s*"([^"]+)"')
_CF_LEGACY_FAIL_TEXT = re.compile(r"Pipeline step failed", re.I)

# Discovery scans log *entries* (not runs). Use a higher cap than query --limit.
DISCOVERY_LOG_LIMIT = 1000

@dataclass
class RunSummary:
    run_id: str
    run_started_at_utc: str
    pipeline_version: str
    step_name: str | None
    project_name: str | None = None
    exit_code: str | None = None
    last_event: str | None = None
    status: str = "UNKNOWN"

    def to_cache_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "run_id": self.run_id,
            "run_started_at_utc": self.run_started_at_utc,
            "pipeline_version": self.pipeline_version,
            "step_name": self.step_name,
            "project_name": self.project_name,
            "status": self.status,
        }
        if self.exit_code:
            data["exit_code"] = self.exit_code
        if self.last_event:
            data["last_event"] = self.last_event
        return data

    @classmethod
    def from_cache_dict(cls, item: dict[str, Any]) -> RunSummary:
        return cls(
            run_id=item["run_id"],
            run_started_at_utc=item["run_started_at_utc"],
            pipeline_version=item["pipeline_version"],
            step_name=item.get("step_name"),
            project_name=item.get("project_name"),
            status=item.get("status", "UNKNOWN"),
            exit_code=item.get("exit_code"),
            last_event=item.get("last_event"),
        )


def extract_log_fields(entry: dict[str, Any]) -> dict[str, Any] | None:
    payload = entry.get("jsonPayload")
    if isinstance(payload, dict) and payload:
        return payload

    text_payload = entry.get("textPayload")
    if not isinstance(text_payload, str) or not text_payload.strip():
        return None

    stripped = text_payload.strip()
    json_start = stripped.find("{")
    if json_start >= 0:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(stripped[json_start:])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    match = _RUN_ID_IN_TEXT.search(stripped)
    if match:
        return {"run_id": match.group(1)}
    return None


def to_utc_window(run_date: str, tz_name: str) -> tuple[str, str]:
    local_start = datetime.strptime(run_date, "%Y-%m-%d").replace(tzinfo=ZoneInfo(tz_name))
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    end_utc = local_end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return start_utc, end_utc


def scheduler_timezone(version: str) -> str:
    pipeline_cfg = PipelinesConfig.get_version_config(version)
    return pipeline_cfg.get("scheduler", {}).get("time_zone", "Etc/UTC")


def _summary_from_payload(
    payload: dict[str, Any],
    version: str,
    *,
    entry_timestamp: str = "",
) -> RunSummary | None:
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None

    run_started_at_utc = payload.get("run_started_at_utc")
    if not isinstance(run_started_at_utc, str) or not run_started_at_utc:
        run_started_at_utc = entry_timestamp or ""

    if not run_started_at_utc:
        return None

    exit_code = payload.get("exit_code")
    event = payload.get("event")
    return RunSummary(
        run_id=run_id,
        run_started_at_utc=run_started_at_utc,
        pipeline_version=payload.get("pipeline_version", version),
        step_name=payload.get("step_name"),
        project_name=payload.get("project_name"),
        exit_code=exit_code if isinstance(exit_code, str) else None,
        last_event=event if isinstance(event, str) else None,
    )


def _query_fields(entry: dict[str, Any]) -> dict[str, str]:
    fields: dict[str, str] = {}
    payload = extract_log_fields(entry) or {}
    labels = entry.get("labels")

    for source in (labels, payload):
        if not isinstance(source, dict):
            continue
        for key in ("run_id", "step_name", "log_source", "pipeline_version", "project_name"):
            value = source.get(key)
            if isinstance(value, str) and value:
                fields[key] = value
    return fields


def _matches_cloud_function_legacy(entry: dict[str, Any], run_id: str) -> bool:
    text_payload = entry.get("textPayload")
    if isinstance(text_payload, str):
        if run_id in text_payload and _CF_LEGACY_FAIL_TEXT.search(text_payload):
            return True

    resource = entry.get("resource")
    if isinstance(resource, dict) and resource.get("type") == "cloud_run_revision":
        fields = _query_fields(entry)
        if fields.get("run_id") == run_id:
            return True

    payload = extract_log_fields(entry) or {}
    if payload.get("exit_code") and payload.get("run_id") == run_id and payload.get("log_source") != "native_deployment":
        return payload.get("log_source") in (None, "cloud_function")
    return False


def _matches_query(entry: dict[str, Any], run_id: str, step: str | None, log_source: str | None) -> bool:
    fields = _query_fields(entry)
    if fields.get("run_id") != run_id:
        if not (log_source == "cloud_function" and _matches_cloud_function_legacy(entry, run_id)):
            return False
    if step and fields.get("step_name") != step:
        return False
    if not log_source:
        return True
    if fields.get("log_source") == log_source:
        return True
    if not fields.get("log_source") and log_source == "cloud_function" and _matches_cloud_function_legacy(entry, run_id):
        return True
    return False


def _discover_filter_base(start_utc: str, end_utc: str, version: str) -> str:
    return (
        f'timestamp>="{start_utc}" '
        f'AND timestamp<"{end_utc}" '
        f'AND (jsonPayload.pipeline_version={json.dumps(version)} OR textPayload:"pipeline_version") '
        f'AND (jsonPayload.run_id:* OR textPayload:"run_id")'
    )


def _instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo:
            return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _order(entry):
    payload = extract_log_fields(entry) or {}
    event = payload.get("event") or ""
    rank = {"run_context_initialized": 1, "pipeline_step_started": 2, "pipeline_step_failed": 3,
            "pipeline_step_finished": 4, "managed_run_failed": 5, "managed_run_succeeded": 5}
    return (_instant(_timeline_timestamp(entry)), rank.get(event, 0), str(event), json.dumps(entry, sort_keys=True))


def _warn_limit(entries, limit):
    if len(entries) >= limit:
        print(f"Log query reached {limit} entries and may be truncated. Increase the limit.", file=sys.stderr)


def discover_runs(version: str, run_date: str, tz_name: str, limit: int = DISCOVERY_LOG_LIMIT) -> list[RunSummary]:
    start, end = to_utc_window(run_date, tz_name)
    project = AigearConfig.get_config().gcp.gcp_project_id
    base = _discover_filter_base(start, end, version)
    groups = [
        ("run_context_initialized", "managed_run_succeeded", "managed_run_failed"),
        ("vm_step_failed", "vm_creation_failed", "managed_vm_dispatch_failed", "managed_vm_dispatch_unconfirmed", "vm_created",
         "vm_created_in_zone", "vm_creation_started", "vm_startup", "pipeline_step_started",
         "pipeline_step_failed", "pipeline_step_finished", "pipeline_step_cancelled", "pipeline_step_unconfirmed"),
    ]
    sources = ('jsonPayload.log_source="cloud_function" OR jsonPayload.log_source="ml_pipeline" '
               'OR jsonPayload.log_source="native_deployment" OR textPayload:"run_id"')
    events = {}
    for names in groups:
        terms = " OR ".join(f'jsonPayload.event="{name}" OR textPayload:"{name}"' for name in names)
        entries = read_logs(filter_expr=f"{base} AND ({sources}) AND ({terms})", project_id=project, limit=limit)
        _warn_limit(entries, limit)
        for entry in entries:
            p = extract_log_fields(entry) or {}
            if p.get("log_source") not in (None, "ml_pipeline", "cloud_function", "native_deployment"):
                continue
            if p.get("pipeline_version") != version or not p.get("run_id"):
                continue
            if p.get("event") and not any(p["event"] in group for group in groups):
                continue
            key = p.get("project_name") or "", version, p["run_id"]
            events.setdefault(key, []).append(entry)
    runs = []
    for group in events.values():
        ordered = sorted(group, key=_order)
        payloads = [extract_log_fields(entry) for entry in ordered]
        starts = [p["run_started_at_utc"] for p in payloads if p.get("run_started_at_utc")]
        if not starts and any(p.get("runtime_schema_version") == 2 for p in payloads):
            continue
        started = min(starts, key=_instant) if starts else _timeline_timestamp(ordered[0])
        if not _instant(start) <= _instant(started) < _instant(end):
            continue
        last = payloads[-1]
        result = _summary_from_payload(dict(last, run_started_at_utc=started), version)
        if result:
            terminal = {p["event"] for p in payloads if p.get("event") in groups[0][1:]}
            result.status = ("CONFLICT" if len(terminal) > 1 else next(iter(terminal)).removeprefix("managed_run_").upper()
                             if terminal else "UNKNOWN")
            result.exit_code = next((str(p["exit_code"]) for p in reversed(payloads) if p.get("exit_code")), None)
            runs.append(result)
    return sorted(runs, key=lambda r: (_instant(r.run_started_at_utc), r.project_name or "", r.run_id), reverse=True)


def query_logs_by_run_id(
    run_id: str,
    step: str | None,
    log_source: str | None,
    limit: int,
    *, version: str | None = None,
) -> list[dict[str, Any]]:
    project_id = AigearConfig.get_config().gcp.gcp_project_id
    cache = dict(project_id=project_id, version=version)
    cached = load_logs_from_cache(run_id, step, log_source, limit, **cache)
    if cached:
        return cached

    clauses = [
        f'(jsonPayload.run_id={json.dumps(run_id)} OR labels.run_id={json.dumps(run_id)} OR textPayload:{json.dumps(run_id)})'
    ]
    if step:
        clauses.append(
            f'(jsonPayload.step_name={json.dumps(step)} OR labels.step_name={json.dumps(step)} OR textPayload:"step_name")'
        )
    if log_source:
        clauses.append(
            f'(jsonPayload.log_source="{log_source}" OR labels.log_source="{log_source}" OR textPayload:"log_source")'
        )
    if version:
        clauses.append(f'(jsonPayload.pipeline_version={json.dumps(version)} OR labels.pipeline_version={json.dumps(version)} '
                       'OR textPayload:"pipeline_version")')
    filter_expr = " AND ".join(clauses)
    entries = read_logs(filter_expr=filter_expr, project_id=project_id, limit=limit)
    _warn_limit(entries, limit)
    matched = [entry for entry in entries if _matches_query(entry, run_id, step, log_source)
               and (not version or _query_fields(entry).get("pipeline_version") == version)]
    payloads = [extract_log_fields(e) or {} for e in matched]
    if len(entries) < limit and version and any(p.get("event") == "managed_run_succeeded" and
            p.get("requested_steps") and p["requested_steps"] == p.get("committed_steps") and
            p.get("archive_status") == "archived" for p in payloads):
        save_logs_to_cache(run_id, step, log_source, limit, matched, **cache)
    return matched


@dataclass
class StepTimelineRow:
    step_name: str
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    detail: str | None = None
    result: str | None = None
    errors: list[str] = field(default_factory=list)


def _format_cf_fail_detail(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    exit_code = payload.get("exit_code")
    if isinstance(exit_code, str) and exit_code:
        parts.append(exit_code)
    docker_image = payload.get("docker_image")
    detail = payload.get("detail")
    if isinstance(docker_image, str) and docker_image:
        suffix = docker_image if not parts else f"({docker_image})"
        parts.append(suffix)
    if isinstance(detail, str) and detail:
        suffix = detail if not parts else f"({detail})"
        parts.append(suffix)
    return " ".join(parts) if parts else payload.get("failure_stage") or "infrastructure failure"


def _format_result_value(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=True, sort_keys=True)
    return str(result)


def _format_duration_cell(duration_ms: int | None, started_at: str | None, finished_at: str | None) -> str:
    if isinstance(duration_ms, int):
        if duration_ms < 1000:
            return f"{duration_ms}ms"
        return f"{duration_ms // 1000}s"
    if started_at and finished_at:
        try:
            start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            end = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
            seconds = max(0, int((end - start).total_seconds()))
            return f"{seconds}s"
        except ValueError:
            pass
    return "—"


def _timeline_timestamp(entry: dict[str, Any]) -> str:
    timestamp = (extract_log_fields(entry) or {}).get("event_time") or entry.get("timestamp", "")
    return timestamp if isinstance(timestamp, str) else ""


def build_step_timeline(
    entries: list[dict[str, Any]],
    *,
    step_filter: str | None = None,
) -> list[StepTimelineRow]:
    states: dict[str, StepTimelineRow] = {}

    ordered = sorted(entries, key=_order)
    confirmed = set()
    planned = []
    attempts = {}
    failed = {}
    for entry in ordered:
        payload = extract_log_fields(entry) or {}
        if payload.get("event") in {"run_context_initialized", "managed_run_succeeded", "managed_run_failed"}:
            planned = payload.get("requested_steps") or planned
            if payload.get("event") == "managed_run_failed" and payload.get("failed_step"):
                failed[payload["failed_step"]] = payload.get("failure_stage")
            prefix = payload.get("committed_steps", [])
            if prefix == planned[:len(prefix)]:
                confirmed.update(prefix)
    seen = set()
    for entry in ordered:
        payload = extract_log_fields(entry) or {}
        event_id = payload.get("event_id")
        if event_id:
            if event_id in seen:
                continue
            seen.add(event_id)
        step_name = _query_fields(entry).get("step_name") or payload.get("failed_step")
        if not isinstance(step_name, str) or not step_name:
            continue
        if step_filter and step_name != step_filter:
            continue

        event = payload.get("event")
        severity = str(
            payload.get("level") or payload.get("severity") or entry.get("severity", "")
        ).upper()
        error_message = payload.get("error_message")
        if not error_message and isinstance(payload.get("error"), str):
            error_message = payload["error"]
        if not error_message and severity in ("ERROR", "CRITICAL", "ALERT", "EMERGENCY"):
            message = payload.get("message") or entry.get("textPayload")
            if message != event:
                error_message = message
        if not event and not error_message:
            continue

        timestamp = _timeline_timestamp(entry)
        log_source = payload.get("log_source")
        attempt = payload.get("attempt_id")
        row = states.get(step_name)
        if row and row.status == "FAILED" and event == "pipeline_step_started" and attempts.get(step_name) == attempt:
            continue
        if row and row.status == "OK" and event not in {"pipeline_step_result", "pipeline_step_finished"}:
            continue
        if attempt and event == "pipeline_step_started" and attempts.get(step_name) != attempt:
            row = None
            attempts[step_name] = attempt
        if attempt and attempts.get(step_name, attempt) != attempt and event != "pipeline_step_finished":
            continue
        if row is None:
            row = StepTimelineRow(step_name=step_name, status="UNKNOWN")
            states[step_name] = row

        if isinstance(error_message, str) and error_message.strip():
            failure_stage = payload.get("failure_stage")
            command_exit_code = payload.get("command_exit_code")
            context = str(failure_stage) if failure_stage else ""
            if command_exit_code is not None:
                context += f" (exit code {command_exit_code})"
            error = f"{context.strip()}: {error_message}" if context else error_message
            if payload.get("error_output_truncated"):
                error += "\n[Output truncated to the last 8192 bytes]"
            if error not in row.errors:
                row.errors.append(error)
            if not event:
                row.status = "FAILED"
                row.finished_at = timestamp or row.finished_at
                row.detail = error_message.splitlines()[0]

        if event == "managed_vm_dispatch_unconfirmed":
            if row.status in {"PENDING", "UNKNOWN"}:
                row.status, row.detail = "UNKNOWN", "VM creation unconfirmed"
        elif event == "pipeline_step_unconfirmed":
            row.status = "UNKNOWN"
            row.detail = "Commit or external result unconfirmed"
        elif event == "pipeline_step_started":
            if timestamp:
                if event == "pipeline_step_started" or not row.started_at:
                    row.started_at = timestamp
            row.status = "RUNNING"
        elif event == "pipeline_step_finished":
            if timestamp:
                row.finished_at = timestamp
            row.status = "OK"
            duration_ms = payload.get("duration_ms")
            if isinstance(duration_ms, int):
                row.duration_ms = duration_ms
        elif event == "pipeline_completed" and payload.get("runtime_schema_version") != 2:
            if timestamp:
                row.finished_at = timestamp
            row.status = "OK"
        elif event == "pipeline_step_result":
            row.result = _format_result_value(payload.get("result"))
        elif event == "pipeline_step_cancelled":
            if row.status in ("PENDING", "UNKNOWN", "CANCELLED"):
                row.status = "CANCELLED"
                row.detail = payload.get("detail") or (
                    f"Stopped after {payload.get('failed_step', 'previous step')} failed"
                )
        elif event in (
            "pipeline_step_failed",
            "managed_run_failed",
            "managed_vm_dispatch_failed",
            "vm_step_failed",
            "vm_creation_failed",
            "task_validation_failed",
            "pipeline_command_build_failed",
        ):
            if timestamp:
                row.finished_at = timestamp
            row.status = "FAILED"
            duration_ms = payload.get("duration_ms")
            if isinstance(duration_ms, int):
                row.duration_ms = duration_ms
            if event in {"managed_run_failed", "managed_vm_dispatch_failed"}:
                row.detail = row.detail or payload.get("failure_stage") or event
            elif event == "vm_creation_failed":
                row.detail = "vm_creation_failed"
            elif event in ("task_validation_failed", "pipeline_command_build_failed"):
                row.detail = str(error_message or event)
            elif event == "vm_step_failed" or log_source == "cloud_function" or payload.get("exit_code"):
                if (
                    event != "vm_step_failed"
                    or payload.get("exit_code") != "pipeline_failed"
                    or not row.detail
                ):
                    row.detail = _format_cf_fail_detail(payload)
            else:
                error_message = payload.get("error_message")
                row.detail = str(error_message) if error_message is not None else "step failed"

            detail = payload.get("detail")
            if isinstance(detail, str) and detail and detail not in row.errors:
                row.errors.append(detail)

    for name in planned:
        row = states.setdefault(name, StepTimelineRow(name, "PENDING"))
        if name in failed and name not in confirmed:
            row.status, row.detail = "FAILED", row.detail or failed[name]
        if name in confirmed:
            if row.status in {"FAILED", "CANCELLED"}:
                row.errors.append("Conflicting commit and failure events")
            row.status = "OK"
            row.detail = "Committed (run event)" if not row.finished_at or row.errors else row.detail
    rows = list(states.values())
    if step_filter:
        rows = [row for row in rows if row.step_name == step_filter]
    rows.sort(key=lambda item: (planned.index(item.step_name) if item.step_name in planned else len(planned),
                                item.started_at or "9999"))
    return rows


def format_step_timeline(
    rows: list[StepTimelineRow],
    *,
    run_id: str,
    show_hint: bool = True,
) -> list[str]:
    if not rows:
        return ["No step timeline entries found."]

    lines = [f"=== Step timeline (run_id={run_id}) ==="]
    display_rows = []
    for row in rows:
        started = row.started_at or "—"
        finished = row.finished_at or "—"
        duration = _format_duration_cell(row.duration_ms, row.started_at, row.finished_at)
        detail = row.detail or (row.result if row.status == "OK" else None) or "—"
        display_rows.append((row.step_name, row.status, started, finished, duration, detail))

    step_width = max(15, len("STEP"), *(len(item[0]) for item in display_rows))
    status_width = max(8, len("STATUS"), *(len(item[1]) for item in display_rows))
    started_width = max(len("STARTED (UTC)"), *(len(item[2]) for item in display_rows))
    finished_width = max(len("FINISHED (UTC)"), *(len(item[3]) for item in display_rows))
    duration_width = max(9, len("DURATION"), *(len(item[4]) for item in display_rows))

    header = (
        f"{'STEP':<{step_width}} {'STATUS':<{status_width}} "
        f"{'STARTED (UTC)':<{started_width}} "
        f"{'FINISHED (UTC)':<{finished_width}} "
        f"{'DURATION':<{duration_width}} DETAIL"
    )
    lines.append(header)

    for step_name, status, started, finished, duration, detail in display_rows:
        lines.append(
            f"{step_name:<{step_width}} {status:<{status_width}} "
            f"{started:<{started_width}} {finished:<{finished_width}} "
            f"{duration:<{duration_width}} {detail}"
        )

    failed_rows = [row for row in rows if row.status == "FAILED"]
    if failed_rows:
        lines.extend(["", "=== Failure details ==="])
        for row in failed_rows:
            lines.append(f"{row.step_name}:")
            if row.errors:
                for error in row.errors:
                    lines.extend(f"  {line}" for line in error.splitlines())
            else:
                lines.append("  No error message was captured; only the failure summary is available.")
                lines.append("  VM command errors require the updated Cloud Function startup script.")

    if show_hint:
        lines.append("")
        lines.append(
            "Hint: use --step <name> to filter one step; use --format full for raw JSON logs."
        )
    return lines
