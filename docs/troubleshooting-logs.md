# Troubleshooting pipeline failures with logs

## Find the execution

Start with the configured project and scheduler time zone. For example, a Tokyo Run that starts just before midnight belongs to the earlier date, even if training finishes the next morning.

```bash
aigear-logs --version logistic_regression --run-date YYYY-MM-DD --time-zone Asia/Tokyo
aigear-task history --version logistic_regression --limit 20
aigear-logs --version logistic_regression --run-id RUN_ID --format concise
aigear-logs --version logistic_regression --run-id RUN_ID --format json
aigear-task status --version logistic_regression --run-id RUN_ID --json
```

Discovery searches both Run events and VM or step events in the half-open local day. It merges results by project, version and Run ID. The start timestamp determines the date. Actual event time determines the last event. If all start-day logs are missing, a terminal event on the next day may be the only evidence. Use history or the Run ID directly.

When a query reaches its limit, increase `--discovery-limit` for discovery or `--limit` for details. Requery running or incomplete results directly. Discovery always reads Cloud Logging. Detail cache keys include the project, version, Run, filters and limit.

## Read the timeline

| Status | Evidence | Next check |
|---|---|---|
| PENDING | Requested, with no evidence that the step has begun | Check the preceding commit and callback |
| UNKNOWN | VM creation only, an unconfirmed result or incomplete evidence | Check the exact Run and dispatch receipt |
| RUNNING | The worker reported a start after claiming the attempt | Check the active attempt and its latest event |
| OK | A confirmed finish or explicit commit | Check the snapshot, Release or service separately |
| FAILED | Explicit failure evidence | Keep the first specific error and its failure stage |
| CANCELLED | Explicit cancellation | Trace the earlier failure |

A successful Run alone cannot prove a step outside its committed prefix. The CLI can supplement incomplete or conflicting events from an exact summary, then a matching current workspace. It reads the selected training bucket without listing history, querying Compute Engine or attempting recovery. With insufficient permissions it keeps the available log evidence and reports the gap. For ambiguous projects or versions, inspect the separate groups and provide `--version` with the matching project configuration.

## Locate the failure

```bash
aigear-logs --version VERSION --run-id RUN_ID --step training --format full --log-source ml_pipeline
aigear-logs --version VERSION --run-id RUN_ID --step model_service --format full --log-source native_deployment
aigear-logs --version VERSION --run-id RUN_ID --format full --log-source cloud_function --limit 500
aigear-logs --version VERSION --run-id RUN_ID --format full --log-source all
```

| Source | Events and interpretation |
|---|---|
| `cloud_function` | `run_context_initialized` follows acceptance. `managed_vm_dispatch_failed` records definite failure. `managed_vm_dispatch_unconfirmed` requires checking the insert operation and instance identity. `managed_request_rejected` can occur before any Run exists. |
| `ml_pipeline` | `pipeline_step_started`, `pipeline_step_finished` and `pipeline_step_failed` carry the step identity. Look for error_type and error_message. Python recovery can also emit Run events. |
| `native_deployment` | The VM reports the claimed deployment attempt, elapsed time, exit code and failure stage. `pipeline_step_unconfirmed` requires checking the intent and actual resources. |
| Run events | `managed_run_succeeded` and `managed_run_failed` report execution outcome, requested and committed steps and archive_status. An archive_pending result calls for archive repair. |

For a training exception, retain the earliest specific Python error even when a later infrastructure event reports a generic container exit. With `gcp.logging=false` lifecycle delivery still runs for workers with a project and Run context. Set the flag to true for individual Python task messages. The optional `emit_step_result(ctx, result)` can provide metrics.

For deployment failures, distinguish YAML extraction, cluster credentials, manifest parsing, apply and guard commit. For an uncertain apply, use the explicit verification procedure in the [operations guide](pipeline-runtime-operations.md). Check all resources and Pod image identities, then check readiness and make a prediction. Avoid rerunning the deployment to repair a log gap.

## Cloud Logging and VM output

Apply a bounded time range in the intended project. A typical Logs Explorer filter is

```text
jsonPayload.pipeline_version="logistic_regression"
jsonPayload.run_id="RUN_ID"
(jsonPayload.log_source="cloud_function" OR jsonPayload.log_source="ml_pipeline" OR jsonPayload.log_source="native_deployment")
```

For incomplete command diagnostics, check serial output on the matching VM while it is available. Serial output and Cloud Logging have different retention and collection paths. Redact credentials, payloads and signed URLs before sharing any evidence.

## Redeploy existing Cloud Function source

For an authorized rollout, verify the target project, Function, topic and service account before running this command. It writes the bundled source under `cloud_function/` and deploys it. Use an isolated target for acceptance.

```bash
python - <<'PY'
from aigear.common.config import AppConfig
from aigear.infrastructure.gcp.function import CloudFunction

gcp = AppConfig.aigear().gcp
CloudFunction(
    function_name=gcp.cloud_function.function_name,
    region=gcp.location,
    entry_point="cronjobProcessPubSub",
    topic_name=gcp.pub_sub.topic_name,
    project_id=gcp.gcp_project_id,
    service_account=f"{gcp.iam.account_name}@{gcp.gcp_project_id}.iam.gserviceaccount.com",
    project_name=AppConfig.project_name() or "",
).deploy()
PY
```

On PowerShell, run the Python statements in a Python session. Existing Function code requires an explicit rollout. Verify the deployed revision, rendered topic and bundled guard. Read back the Job and trigger it through Scheduler. Compare the start event, committed prefix, terminal event and archived summary. Keep the original investigation environment unchanged.
