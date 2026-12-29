from __future__ import annotations

import argparse
import json
import sys
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from aigear.deploy.gcp.logs_discovery_cache import clear_discovery_cache
from aigear.deploy.gcp.run_logs import (
    DISCOVERY_LOG_LIMIT,
    RunSummary,
    StepTimelineRow, extract_log_fields,
    build_step_timeline,
    discover_runs,
    format_step_timeline,
    query_logs_by_run_id,
    scheduler_timezone,
)

_ALL_LOG_SOURCES = ("cloud_function", "ml_pipeline", "native_deployment")


def _select_run_interactively(runs: list[RunSummary]) -> RunSummary | None:
    print("Multiple runs found. Select one run_id:")
    for idx, item in enumerate(runs, start=1):
        extra = ""
        if item.exit_code:
            extra += f" exit_code={item.exit_code}"
        if item.last_event:
            extra += f" event={item.last_event}"
        print(
            f"{idx}. run_id={item.run_id} "
            f"run_started_at_utc={item.run_started_at_utc} "
            f"step={item.step_name or '—'}{extra}"
        )
    raw = input("Enter selection number: ").strip()
    try:
        selected_index = int(raw)
    except ValueError:
        print("Invalid selection.")
        return None
    if not (1 <= selected_index <= len(runs)):
        print("Selection out of range.")
        return None
    return runs[selected_index - 1]


def _print_logs(entries: list[dict[str, Any]]) -> None:
    if not entries:
        print("No logs found.")
        return
    for entry in entries:
        payload = entry.get("jsonPayload")
        timestamp = entry.get("timestamp", "")
        if isinstance(payload, dict):
            print(f"[{timestamp}] {json.dumps(payload, ensure_ascii=True)}")
            continue
        text_payload = entry.get("textPayload")
        if text_payload:
            print(f"[{timestamp}] {text_payload}")
            continue
        print(f"[{timestamp}] {json.dumps(entry, ensure_ascii=True)}")


def _normalize_step(step: str) -> str | None:
    if not step or step == "all":
        return None
    return step


def _collect_log_entries(
    run_id: str,
    step: str | None,
    log_source: str,
    limit: int,
    *, version=None,
) -> list[dict[str, Any]]:
    if log_source == "all":
        entries: list[dict[str, Any]] = []
        for source in _ALL_LOG_SOURCES:
            entries.extend(
                query_logs_by_run_id(
                    run_id=run_id,
                    step=step,
                    log_source=source,
                    limit=limit,
                    version=version,
                )
            )
        return entries

    return query_logs_by_run_id(
        run_id=run_id,
        step=step,
        log_source=log_source or None,
        limit=limit,
        version=version,
    )


def _evidence(entries, rows, run_id, version, step):
    from contextlib import closing
    from aigear.common.config import AigearConfig, AppConfig
    from aigear.common.asset_runtime import training_bucket
    from aigear.management.pipeline_runtime import read_run_result

    payloads = [extract_log_fields(entry) or {} for entry in entries]
    terminals = {p["event"] for p in payloads if p.get("event") in {"managed_run_succeeded", "managed_run_failed"}}
    notes = []
    if len(terminals) > 1:
        notes.append("Conflicting terminal events")
    if any("Conflicting commit and failure events" in row.errors for row in rows):
        notes.append("Conflicting commit and failure events")
    if "managed_run_succeeded" in terminals and any(row.status == "FAILED" for row in rows):
        notes.append("Run success conflicts with step failure")
    if not notes and len(terminals) == 1 and rows and all(row.status in {"OK", "FAILED", "CANCELLED"} for row in rows):
        return notes
    if not version:
        return ["Specify --version to check the exact Run record."]
    try:
        config = AigearConfig.get_config()
        projects = {p["project_name"] for p in payloads if p.get("project_name")}
        if not config.gcp.bucket.on or (projects and projects != {AppConfig.project_name()}):
            return ["No matching configured project and training bucket."]
        with closing(training_bucket(config, version, readonly=True)) as bucket:
            evidence = read_run_result(bucket, version, run_id)
    except Exception as exc:
        return notes + [f"Run evidence unavailable ({type(exc).__name__}). Showing log evidence."]
    if not evidence:
        return notes + ["No matching Run record. Showing log evidence."]
    source = evidence["source"]
    notes.append(f"Evidence from {source}, Run {evidence['status']}")
    if terminals and "managed_run_" + evidence["status"] not in terminals:
        notes.append("Run result conflicts with logs")
    indexed = {row.step_name: row for row in rows}
    for name in evidence["requested_steps"]:
        if step and name != step:
            continue
        row = indexed.get(name)
        if row is None:
            row = StepTimelineRow(name, "PENDING" if evidence["status"] == "waiting" else "UNKNOWN")
            rows.append(row)
        if name in evidence["committed_steps"]:
            if row.status in {"FAILED", "CANCELLED"}:
                notes.append(f"{name} failure conflicts with committed step")
            row.status, row.detail = "OK", f"Committed ({source})"
        elif row.status == "OK":
            notes.append(f"{name} completion conflicts with {source}")
            row.status = "UNKNOWN"
    return notes


def _print_timeline(run_id, step, log_source, limit, *, show_hint, version=None, structured=False):
    from dataclasses import asdict
    entries = _collect_log_entries(run_id, step, log_source, limit, version=version)
    groups = {}
    for entry in entries:
        payload = extract_log_fields(entry) or {}
        labels = entry.get("labels") or {}
        group = (payload.get("project_name") or "", payload.get("pipeline_version") or labels.get("pipeline_version") or version or "")
        groups.setdefault(group, []).append(entry)
    if not groups:
        groups[("", version or "")] = []
    results = []
    for (project, candidate), group in sorted(groups.items()):
        rows = build_step_timeline(group, step_filter=step)
        notes = (["Ambiguous Run identity. Specify --version and check the project."] if len(groups) > 1
                 else _evidence(group, rows, run_id, candidate, step))
        results.append(dict(project_name=project, pipeline_version=candidate, run_id=run_id,
                            steps=[asdict(row) for row in rows], notes=notes))
        if not structured:
            if len(groups) > 1:
                print(f"Project {project} / version {candidate}")
            for line in format_step_timeline(rows, run_id=run_id, show_hint=show_hint):
                print(line)
            for note in notes:
                print(note)
    if structured:
        print(json.dumps(results, ensure_ascii=False))


def _query_logs(run_id: str, step: str | None, log_source: str, limit: int, *, version=None) -> None:
    if log_source == "all":
        for index, source in enumerate(_ALL_LOG_SOURCES):
            if index > 0:
                print()
            print(f"=== {source} logs ===")
            _print_logs(
                query_logs_by_run_id(
                    run_id=run_id,
                    step=step,
                    log_source=source,
                    limit=limit,
                    version=version,
                )
            )
        return

    _print_logs(
        query_logs_by_run_id(
            run_id=run_id,
            step=step,
            log_source=log_source or None,
            limit=limit,
            version=version,
        )
    )


def get_argument() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover and query GCP logs by run metadata.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", default="", help="Pipeline version. Required for discovery.")
    parser.add_argument("--run-date", default="", help="Run date in scheduler timezone (YYYY-MM-DD).")
    parser.add_argument("--run-id", default="", help="Directly query logs by run_id.")
    parser.add_argument(
        "--step",
        default="all",
        help="Step name filter. Default 'all' shows every step.",
    )
    parser.add_argument(
        "--format",
        choices=["full", "concise", "json"],
        default="concise",
        help="Output format: 'concise' step timeline (default), 'full' raw JSON logs.",
    )
    parser.add_argument(
        "--log-source",
        default="",
        choices=["", *_ALL_LOG_SOURCES, "all"],
        help="Optional source filter.",
    )
    parser.add_argument(
        "--time-zone",
        default="",
        help="Timezone for --run-date. Defaults to env.json scheduler.time_zone.",
    )
    parser.add_argument(
        "--limit", type=int, default=200, help="Max logs to return when querying by run_id."
    )
    parser.add_argument(
        "--discovery-limit",
        type=int,
        default=DISCOVERY_LOG_LIMIT,
        help="Max Cloud Logging entries to scan when discovering runs (default: 1000).",
    )
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="Clear local log query cache and exit.",
    )
    return parser.parse_args()


def gcp_logs() -> None:
    args = get_argument()

    if args.clear_cache:
        clear_discovery_cache()
        print("Log query cache cleared.")
        return

    step = _normalize_step(args.step)

    if args.run_id:
        if args.format != "full":
            _print_timeline(
                run_id=args.run_id,
                step=step,
                log_source=args.log_source,
                limit=args.limit,
                version=args.version or None,
                show_hint=step is None,
                structured=args.format == "json",
            )
        else:
            _query_logs(
                run_id=args.run_id,
                step=step,
                log_source=args.log_source,
                limit=args.limit,
                version=args.version or None,
            )
        return

    if not args.version:
        print("Missing required argument: --version")
        return
    if not args.run_date:
        print("Missing required argument: --run-date when --run-id is not provided")
        return

    tz_name = args.time_zone or scheduler_timezone(args.version)
    try:
        runs = discover_runs(
            version=args.version,
            run_date=args.run_date,
            tz_name=tz_name,
            limit=args.discovery_limit,
        )
    except ValueError:
        print("Invalid --run-date format. Expected YYYY-MM-DD.")
        return
    except ZoneInfoNotFoundError:
        print(f"Unknown timezone: {tz_name}")
        return

    if not runs:
        print("No runs discovered for the given date/version. A later terminal event alone cannot identify the start day. Try --run-id or aigear-task history.")
        return

    selected: RunSummary | None
    if len(runs) == 1:
        selected = runs[0]
        if args.format != "json":
            print(f"Discovered one run: {selected.run_id}")
    else:
        if not sys.stdin.isatty():
            if args.format == "json":
                print(json.dumps([item.to_cache_dict() for item in runs]))
            else:
                for run in runs:
                    print(run.run_started_at_utc, run.project_name or "", run.run_id, run.status, run.last_event or "")
                print("Multiple runs found. Re-run with --run-id in non-interactive mode.")
            return
        selected = _select_run_interactively(runs)
        if not selected:
            return

    if args.format != "full":
        _print_timeline(
            run_id=selected.run_id,
            step=step,
            log_source=args.log_source,
            limit=args.limit,
            version=args.version or None,
            show_hint=step is None,
            structured=args.format == "json",
        )
    else:
        _query_logs(
            run_id=selected.run_id,
            step=step,
            log_source=args.log_source,
            limit=args.limit,
            version=args.version or None,
        )
