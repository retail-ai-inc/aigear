import crypto from 'node:crypto';
import { readFileSync } from 'node:fs';
import { google } from 'googleapis';
import functions from '@google-cloud/functions-framework';
import { Logging } from '@google-cloud/logging';
import { CloudRunProtocol, GCSManifestStore, dispatchManagedTask, reconcileStoppedStep, requestDigest, validateEnvelope, ExecutionConflict, OperationIncomplete, canonicalSummary } from './asset_protocol.js';
import { sealSnapshots } from './snapshot_protocol.js';

// ─── Config ───────────────────────────────────────────────────────────────────

const CONFIG = {
  projectId: '{{PROJECTID}}',
  projectName: '{{PROJECTNAME}}',
  region:    '{{REGION}}',
  topicName: '{{TOPICSNAME}}',
  // serviceAccount is not hardcoded — fetched at runtime from the metadata server

  vm: {
    // Machine types
    defaultCpuSpec: 'e2-medium',
    defaultGpuSpec: 'n1-standard-4',

    // GPU hardware
    defaultGpuType:  'nvidia-tesla-t4',
    defaultGpuCount: 1,

    // Custom images baked by pre_vm_image.py (pre-installed: Docker, gcloud, kubectl)
    // CPU image: Docker CE + gcloud CLI + kubectl
    defaultCpuImage: 'ml-training-cpu-image',
    // GPU image: Docker CE + NVIDIA Container Toolkit + gcloud CLI + kubectl
    defaultGpuImage: 'ml-training-gpu-image',

    // Disk sizes (GB)
    // ml-training-cpu-image: ~50 GB  → minimum 50 GB
    // ml-training-gpu-image: ~100 GB → minimum 100 GB
    defaultCpuDisk: '50',
    defaultGpuDisk: '100',
    minCpuDisk:     50,
    minGpuDisk:     100,

    // Seconds to wait before self-deleting the VM after the job finishes
    sleepBeforeDelete: 10,
  },
};

CONFIG.fallbackZones = ['a', 'b', 'c'].map(s => `${CONFIG.region}-${s}`);

let _structuredLog = null;

function getStructuredLog() {
  if (!_structuredLog) {
    const logging = new Logging({ projectId: CONFIG.projectId });
    _structuredLog = logging.log('cronjobProcessPubSub');
  }
  return _structuredLog;
}

async function writeStructuredLog(payload, severity = 'INFO') {
  const log = getStructuredLog();
  const entry = log.entry({ severity }, payload);
  await log.write(entry);
}

function buildRunLogFields(task = {}) {
  if (!task || typeof task !== 'object') {
    return {};
  }
  return {
    run_id: task.run_id || undefined,
    run_started_at_utc: task.run_started_at_utc || undefined,
    pipeline_version: task.pipeline_version || undefined,
    step_name: task.step_name || undefined,
    project_name: task.project_name || CONFIG.projectName,
    attempt_id: task.step_attempt_token ? crypto.createHash('sha256').update(task.step_attempt_token).digest('hex').slice(0, 12)
      : task.attempt_id,
    instance_name: task.instance_name || undefined,
    zone: task.zone || undefined,
  };
}

async function writeCloudFunctionLog({
  event,
  message,
  severity = 'INFO',
  task = null,
  extra = {},
}) {
  const sanitizedExtra = { ...extra };
  delete sanitizedExtra.log_source;
  delete sanitizedExtra.event;
  delete sanitizedExtra.message;
  const payload = {
    log_source: 'cloud_function',
    event,
    message,
    ...buildRunLogFields(task || {}),
    ...sanitizedExtra,
  };
  try {
    payload.runtime_schema_version = 2;
    payload.event_time = new Date().toISOString();
    const id = [payload.pipeline_version, payload.run_id, payload.step_name, payload.attempt_id, event].join('|');
    payload.event_id = crypto.createHash('sha256').update(id).digest('hex');
    await writeStructuredLog(payload, severity);
  } catch (err) {
    // Keep one stderr fallback in case Cloud Logging write itself fails.
    console.error('Cloud Logging unavailable');
  }
}

// ─── Constants ────────────────────────────────────────────────────────────────

// Terminal Pub/Sub message values
const MSG = {
  PIPELINE_DONE: 'createVMDate',
  EMPTY_QUEUE:   '[]',
};

// Zone-exhausted error keywords (covers both stockout and GPU-not-available-in-zone)
const EXHAUSTED_CODES = [
  'EXHAUSTED',
  'stockout',
  'ZONE_RESOURCE_POOL_EXHAUSTED',
  'acceleratorTypes',   // GPU type absent from a zone (404)
];

// Non-retryable VM errors — retrying other zones or redelivering the message cannot help
const FATAL_VM_ERROR_CODES = [
  'NOT_FOUND',
  'INVALID_ARGUMENT',
  'INVALID_ARG_VALUE',
];

// ─── Utilities ────────────────────────────────────────────────────────────────

const INSERT_OPERATION_WAIT_MS = 20000;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function resolveStepName(task) {
  return task.step_name || 'model_service';
}

function sanitizeLabelValue(value) {
  const lowered = String(value || '').toLowerCase();
  const sanitized = lowered.replace(/[^a-z0-9_-]/g, '-').slice(0, 63);
  return sanitized || 'na';
}

function getPublishTimeIso(cloudEvent) {
  return cloudEvent?.data?.message?.publishTime || cloudEvent?.time || '';
}

/**
 * Converts a Python import path to the absolute yaml path inside the container.
 *
 * Structure of model_class_path:  <package dirs>.<module file>.<ClassName>
 *
 *   e.g. "src.pipelines.logistic_regression.model_service.logistic_regression_service.ModelService"
 *         └──────────────── directory part ───────────────┘  └────── .py file ──────┘  └─ class ─┘
 *
 * The Dockerfile sets WORKDIR /ms, so the absolute path inside the container is:
 *   /ms/<directory part>/grpc_deployment_<env>.yaml
 *
 * Rule: drop the last two segments (class name + .py file name),
 *       join the rest with '/', prepend /ms/, append /grpc_deployment_<env>.yaml.
 *
 * The env value comes from the Pub/Sub message field "env" (set by the scheduler).
 * It must match the filename generated by aigear-deploy-model (helm_chart.py).
 *
 * @param {string} modelClassPath  e.g. "src.pipelines...ModelService"
 * @param {string} env             e.g. "staging" | "production"
 * @returns {string}               e.g. "/ms/src/pipelines/.../grpc_deployment_staging.yaml"
 */
function modelClassPathToYaml(modelClassPath, env) {
  const parts = modelClassPath.split('.');
  const last  = parts[parts.length - 1];
  // parts[-1] = class name (PascalCase)
  // parts[-2] = .py file name (snake_case)
  // Everything before those two segments is the directory path
  const dirParts = /^[A-Z]/.test(last) ? parts.slice(0, -2) : parts;
  return '/ms/' + dirParts.join('/') + `/grpc_deployment_${env}.yaml`;
}

/**
 * Validates required fields on the current task object.
 */
function validateTask(current) {
  if (!current.docker_image) throw new Error('Missing required field: docker_image');
  if (!current.vm_name)      throw new Error('Missing required field: vm_name');
  if (!current.step_name && !current.model_class_path) {
    throw new Error('Task must specify step_name or model_class_path (or both)');
  }
}

/**
 * Builds the pipeline command for the VM startup script.
 *
 * The venv name comes from env.json → pipelines.<name>.venv_pl,
 * and must match the venv directory created in Dockerfile.pl by uv.
 *
 * Base path is fixed to {{VENVBASEDIR}}/ — must stay in sync with:
 *   aigear/common/constant.py  VENV_BASE_DIR = "/opt/venv"
 *
 * The venv name is user-supplied (per pipeline, per Dockerfile), so it is
 * validated to prevent path traversal. Names must be alphanumeric, hyphens,
 * or underscores only.
 *
 * @param {object} current  Task object from the Pub/Sub message
 * @returns {string}        Shell command fragment, or '' when step_name is absent
 */
const SAFE_SHELL_ARG = /^[a-zA-Z0-9_-]+$/;

function assertSafeShellArg(value, label) {
  if (!value || !SAFE_SHELL_ARG.test(value)) {
    throw new Error(
      `Invalid ${label} "${value}": only alphanumerics, hyphens, and underscores are allowed`
    );
  }
}

function buildPipelineCommand(current) {
  if (!current.step_name) return '';
  if (current.step_name === 'model_service' && current.model_class_path) return '';

  assertSafeShellArg(current.pipeline_version, 'pipeline_version');
  assertSafeShellArg(current.step_name, 'step_name');

  const baseArgs = `--version ${current.pipeline_version} --step ${current.step_name}`;

  if (!current.venv) {
    return `aigear-task workflow ${baseArgs}`;
  }

  assertSafeShellArg(current.venv, 'venv');

  return `{{VENVBASEDIR}}/${current.venv}/bin/aigear-task workflow ${baseArgs}`;
}

/**
 * JSON prefix for VM fatal_error Pub/Sub payloads; shell appends ,"exit_code":"<arg>".
 */
function buildFatalErrorMessagePrefix({
  runId,
  runStartedAtUtc,
  pipelineVersion,
  projectName,
  stepName,
  dockerImage,
  cancelledSteps = [],
  assetContext,
}) {
  const json = JSON.stringify({
    error: true,
    ...(assetContext ? { worker_stopped: true } : {}),
    ...(assetContext ? { asset_context: assetContext } : {}),
    run_id: runId || undefined,
    run_started_at_utc: runStartedAtUtc || undefined,
    pipeline_version: pipelineVersion || undefined,
    step_name: stepName || undefined,
    project_name: projectName || undefined,
    docker_image: dockerImage || undefined,
    cancelled_steps: cancelledSteps.length ? cancelledSteps : undefined,
  });
  return json.slice(0, -1);
}

// ─── Startup Script ───────────────────────────────────────────────────────────

/**
 * Builds the VM startup script.
 *
 * Because the custom VM images (ml-training-cpu-image / ml-training-gpu-image)
 * already have Docker, gcloud, and kubectl pre-installed, the script only needs to:
 *   1. Authenticate Docker to Artifact Registry
 *   2. Pull the application image
 *   3. Run the pipeline step (if any)
 *   4. Extract the deployment yaml from the image and run kubectl apply (if any)
 *   5. Publish the next Pub/Sub message and self-delete the VM
 *
 * @param {object} p
 * @param {string} p.dockerImage
 * @param {string} p.gpuFlag          '--gpus all' or ''
 * @param {string} p.pipelineCommand  empty → skip pipeline step
 * @param {string} p.yamlPathInImage  empty → skip deploy step
 * @param {string} p.nextMessage      serialised JSON for the next Pub/Sub message
 * @param {string} p.topicName
 * @param {string} p.gkeCluster   GKE cluster name (from task field gke_cluster)
 * @param {string} p.gkeZone      GKE cluster zone  (from task field gke_zone)
 * @returns {string}
 */
export function buildStartupScript({
  dockerImage,
  gpuFlag,
  pipelineCommand,
  yamlPathInImage,
  nextMessage,
  topicName,
  gkeCluster,
  gkeZone,
  runId,
  runStartedAtUtc,
  pipelineVersion,
  projectName,
  stepName,
  assetContext,
}) {
  // Single-quote-escape all values interpolated into shell to prevent injection
  const esc = s => s.replace(/'/g, "'\\''");

  const fatalErrorPrefix = buildFatalErrorMessagePrefix({
    runId,
    runStartedAtUtc,
    pipelineVersion,
    projectName,
    stepName,
    dockerImage,
    assetContext,
    cancelledSteps: JSON.parse(nextMessage).map(task => buildRunLogFields(task)),
  });
  const nativeManagement = assetContext && !pipelineCommand;
  const nativeFields = nativeManagement ? { ...buildRunLogFields(assetContext), log_source: 'native_deployment',
    execution_type: 'native', runtime_schema_version: 2 } : {};
  const managementGuard = nativeManagement ? `
native_event() {
  local event_payload
  event_payload=$(python3 - '${esc(JSON.stringify(nativeFields))}' "$1" "$2" "$3" "$SECONDS" <<'NATIVE_EVENT'
import sys, hashlib, json, datetime
fields = json.loads(sys.argv[1])
event, stage, code, seconds = sys.argv[2:]
fields.update(event=event, message=event, event_time=datetime.datetime.now(datetime.timezone.utc).isoformat(),
              duration_ms=int(seconds)*1000, exit_code=int(code))
if stage:
    fields.update(failure_layer="infrastructure", failure_stage=stage)
key = "|".join([fields[k] for k in ("pipeline_version", "run_id", "step_name", "attempt_id", "event")])
fields["event_id"] = hashlib.sha256(key.encode()).hexdigest()
print(json.dumps(fields))
NATIVE_EVENT
  ) || return 0
  gcloud logging write aigear-task "$event_payload" --payload-type=json >/dev/null 2>&1 || true
}

management_transition() {
  python3 - "$1" '${esc(JSON.stringify(assetContext))}' "\${2:-}" "\${deploy_json:-}" <<'AIGEAR_GUARD_PY'
${readFileSync(new URL('./management_guard.py', import.meta.url), 'utf8')}
AIGEAR_GUARD_PY
}
management_worker=$(management_transition claim) || exit 1
SECONDS=0
native_event pipeline_step_started "" 0
` : '';
  const managementCommit = nativeManagement ? `
management_transition commit "$management_worker" >/dev/null ||
  management_transition commit "$management_worker" >/dev/null ||
  { native_event pipeline_step_unconfirmed management_commit 1; exit 1; }
native_event pipeline_step_finished "" 0
` : '';

  // Shared handler: publish terminal error to Pub/Sub and delete this VM.
  const fatalErrorFn = `
# Capture command output while keeping it visible in the VM startup logs.
error_log=$(mktemp /tmp/aigear-step-error.XXXXXX)
run_logged_command() {
  "$@" 2>&1 | tee "$error_log"
}

# Publish a terminal error and delete this VM (stops the Pub/Sub pipeline).
fatal_error() {
  local exit_code="$1"
  local failure_stage="$2"
  local command_exit_code="$3"
  local error_payload
  if [ -n "\${management_worker:-}" ]; then
    if [ "$failure_stage" = "kubectl_apply" ] || [ "$failure_stage" = "deployment_readiness" ] || [ "$failure_stage" = "deployment_intent" ]; then
      native_event pipeline_step_unconfirmed "$failure_stage" "$command_exit_code"
    else
      native_event pipeline_step_failed "$failure_stage" "$command_exit_code"
    fi
  fi
  error_payload=$(python3 - '${esc(fatalErrorPrefix)}' "$exit_code" "$failure_stage" "$command_exit_code" "$error_log" <<'PY'
import json
import sys

payload = json.loads(sys.argv[1] + "}")
payload.update(exit_code=sys.argv[2], failure_stage=sys.argv[3], command_exit_code=int(sys.argv[4]))
with open(sys.argv[5], "rb") as stream:
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(max(0, size - 8192))
    output = stream.read().decode("utf-8", errors="replace").strip()
payload["error_message"] = output or "Command failed without output"
payload["error_output_truncated"] = size > 8192
print(json.dumps(payload, ensure_ascii=True))
PY
) || error_payload='${esc(fatalErrorPrefix)},"exit_code":"'"$exit_code"'"}'
  ${assetContext ? 'echo "Managed step failed: $failure_stage ($exit_code)"' : 'echo "$error_payload"'}
  rm -f "$error_log"
  gcloud pubsub topics publish '${esc(topicName)}' --message "$error_payload" ${assetContext ? '|| exit 1' : '|| true'}
  gcp_zone=$(curl -sf -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/zone | cut -d/ -f4)
  sleep ${CONFIG.vm.sleepBeforeDelete}
  gcloud compute instances delete "$(hostname | cut -d. -f1)" --zone "$gcp_zone" --quiet
  exit 1
}
`;

  // ── Pipeline step ────────────────────────────────────────────────────────────
  // A pipeline failure is fatal: publish an error message, then delete the VM.
  const dockerEnvArgs = [
    `-e AIGEAR_RUN_ID='${esc(runId || '')}'`,
    `-e AIGEAR_RUN_STARTED_AT_UTC='${esc(runStartedAtUtc || '')}'`,
    `-e AIGEAR_PIPELINE_VERSION='${esc(pipelineVersion || '')}'`,
    `-e AIGEAR_STEP_NAME='${esc(stepName || '')}'`,
    `-e AIGEAR_PROJECT_NAME='${esc(projectName || '')}'`,
    ...(assetContext?.input_version ? [`-e AIGEAR_INPUT_VERSION='${esc(assetContext.input_version)}'`] : []),
    ...(assetContext ? [
      `-e AIGEAR_OWNER_TOKEN='${esc(assetContext.owner_token)}'`,
      `-e AIGEAR_STEP_ATTEMPT_TOKEN='${esc(assetContext.step_attempt_token)}'`,
      `-e AIGEAR_TRAIN_BUCKET='${esc(assetContext.train_bucket)}'`,
    ] : []),
  ].join(' ');

  const runPipeline = pipelineCommand ? `
# ── Pipeline step ──
docker_exit_code=0
run_logged_command docker run ${gpuFlag} ${dockerEnvArgs} '${esc(dockerImage)}' sh -c '${esc(pipelineCommand)}' || docker_exit_code=$?
if [ "$docker_exit_code" -ne 0 ]; then
  fatal_error pipeline_failed pipeline_step "$docker_exit_code"
fi
` : '';

  // ── Deploy step ──────────────────────────────────────────────────────────────
  // A deploy failure is fatal: publish an error message, then delete the VM.
  //
  // gcloud + kubectl are pre-installed in the custom VM image, so no installation needed.
  //
  // Steps:
  //   1. docker create (no run) → docker cp → docker rm   — extract yaml from image
  //   2. gcloud container clusters get-credentials        — fetch GKE kubeconfig
  //      GKE_CLUSTER / GKE_ZONE / GKE_PROJECT must be set as VM metadata or env vars
  //   3. kubectl apply                                     — deploy to the cluster
  //
  // "cmd || step_exit_code=$?" captures a non-zero exit without triggering set -e.
  const runDeploy = yamlPathInImage ? `
# ── Deploy step (VM-native kubectl) ──
deploy_dir=$(mktemp -d) || fatal_error deploy_failed deployment_tempdir 1
deploy_json="$deploy_dir/aigear-deploy.json"
trap 'rm -f "$deploy_json" "$deploy_dir/grpc_deployment.yaml" "$deploy_dir/gke-kubeconfig"; rmdir "$deploy_dir" || true' EXIT
# 1. Extract yaml from image without starting a container
create_exit_code=0
DEPLOY_CID=$(docker create '${esc(dockerImage)}' 2> "$error_log") || create_exit_code=$?
if [ "$create_exit_code" -ne 0 ]; then
  fatal_error docker_image_not_found docker_create "$create_exit_code"
fi
cp_exit_code=0
run_logged_command docker cp "$DEPLOY_CID":'${esc(yamlPathInImage)}' "$deploy_dir/grpc_deployment.yaml" || cp_exit_code=$?
docker rm "$DEPLOY_CID" || true
if [ "$cp_exit_code" -ne 0 ]; then
  fatal_error deploy_failed deployment_yaml_extract "$cp_exit_code"
fi

# 2. Fetch GKE credentials (gcloud pre-installed in the custom VM image)
# gkeCluster / gkeZone are inlined at script-generation time by the Cloud Function
# Explicitly set KUBECONFIG so both gcloud and kubectl use the same file,
# regardless of which user/HOME the metadata script runner uses.
export KUBECONFIG="$deploy_dir/gke-kubeconfig"
credentials_exit_code=0
run_logged_command gcloud container clusters get-credentials '${esc(gkeCluster)}' \
  --region '${esc(gkeZone)}' --project '${esc(CONFIG.projectId)}' || credentials_exit_code=$?
if [ "$credentials_exit_code" -ne 0 ]; then
  rm -f "$deploy_dir/gke-kubeconfig"
  rm -f "$deploy_dir/grpc_deployment.yaml"
  fatal_error deploy_failed gke_get_credentials "$credentials_exit_code"
fi

# 3. Apply (capture exit code without aborting under set -e)
deploy_exit_code=0
kubectl create --dry-run=client -f "$deploy_dir/grpc_deployment.yaml" --validate=false -o json > "$deploy_json" ||
  fatal_error deploy_failed deployment_parse 1
management_transition intent "$management_worker" >/dev/null 2>"$error_log" || fatal_error deploy_failed deployment_intent 1
run_logged_command kubectl apply -f "$deploy_json" --validate=false || deploy_exit_code=$?
if [ "$deploy_exit_code" -eq 0 ]; then
  management_transition applied "$management_worker" >/dev/null 2>"$error_log" ||
    fatal_error deploy_failed deployment_readiness 1
else
  management_transition unknown "$management_worker" >/dev/null || exit 1
fi
rm -f "$deploy_json"
rm -f "$deploy_dir/gke-kubeconfig"
rm -f "$deploy_dir/grpc_deployment.yaml"

if [ "$deploy_exit_code" -ne 0 ]; then
  fatal_error deploy_failed kubectl_apply "$deploy_exit_code"
fi
` : '';

  const startupMarker = JSON.stringify({
    event: 'vm_startup',
    run_id: runId,
    run_started_at_utc: runStartedAtUtc,
    pipeline_version: pipelineVersion,
    step_name: stepName,
    project_name: projectName || undefined,
  });
  const completionMessage = JSON.stringify({
    done: true,
    run_id: runId,
    run_started_at_utc: runStartedAtUtc,
    pipeline_version: pipelineVersion,
    step_name: stepName,
    project_name: projectName || undefined,
  });
  const publishMessage = nextMessage === MSG.EMPTY_QUEUE ? completionMessage : nextMessage;
  const managedMessage = assetContext ? JSON.stringify({
    done: true, asset_context: assetContext, next_tasks: JSON.parse(nextMessage),
  }) : publishMessage;
  const publishCommand = assetContext
    ? `gcloud pubsub topics publish '${esc(topicName)}' --message '${esc(managedMessage)}'`
    : `gcloud pubsub topics publish '${esc(topicName)}' --message '${esc(publishMessage)}'`;

  // Only the final VM may run maintenance, after publishing the terminal callback.
  // The Python entry point rechecks ownership and waits for successful sealing.
  let retention = '';
  if (assetContext && JSON.parse(nextMessage).length === 0) {
    const venv = assetContext.venv;
    if (venv) assertSafeShellArg(venv, 'venv');
    const python = venv ? `{{VENVBASEDIR}}/${venv}/bin/python` : 'python';
    const workspace = `gs://${assetContext.train_bucket}/running/${pipelineVersion}/manifest.json`;
    retention = `
if ! policy=$(gcloud storage cat '${esc(workspace)}' | python3 -c 'import json,sys; print((json.load(sys.stdin).get("execution") or {}).get("keep_latest") or "")'); then
  echo '{"severity":"WARNING","event":"asset_retention_probe_failed"}' >&2
elif [ -n "$policy" ]; then
  docker run --rm ${dockerEnvArgs} '${esc(dockerImage)}' sh -c '${esc(python)} -m aigear.management.retention' ||
    echo '{"severity":"WARNING","event":"asset_auto_retire_failed"}' >&2
fi`;
  }

  // gcloud and docker are already on PATH in the custom image — no sudo needed.
  // nextMessage is inlined as a literal string by the Cloud Function at script-generation
  // time — the esc() function ensures single-quote safety for shell injection.
  return `#!/bin/bash
set -euo pipefail
${fatalErrorFn}

echo '${esc(startupMarker)}'

# Authenticate Docker to Artifact Registry (gcloud pre-installed in custom image)
# Extract registry hostname from the image path (e.g. asia-northeast1-docker.pkg.dev)
REGISTRY=$(echo '${esc(dockerImage)}' | cut -d/ -f1)
auth_exit_code=0
run_logged_command gcloud auth configure-docker "$REGISTRY" --quiet || auth_exit_code=$?
if [ "$auth_exit_code" -ne 0 ]; then
  fatal_error registry_auth_failed registry_auth "$auth_exit_code"
fi

pull_exit_code=0
run_logged_command docker pull '${esc(dockerImage)}' || pull_exit_code=$?
if [ "$pull_exit_code" -ne 0 ]; then
  fatal_error docker_image_not_found docker_pull "$pull_exit_code"
fi
${runPipeline}
${managementGuard}
${runDeploy}
${managementCommit}
rm -f "$error_log"
# ── Notify next step and self-delete ──
${publishCommand}
${retention}
gcp_zone=$(curl -sf -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/zone | cut -d/ -f4)
sleep ${CONFIG.vm.sleepBeforeDelete}
gcloud compute instances delete "$(hostname | cut -d. -f1)" --zone "$gcp_zone" --quiet
`;
}

// ─── VM Config ────────────────────────────────────────────────────────────────

/**
 * Fetches the runtime service account email from the GCE metadata server.
 * Works for both Cloud Functions and GCE VMs — no hardcoding needed.
 *
 * @returns {Promise<string>}
 */
async function getRuntimeServiceAccount() {
  const url = 'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email';
  const res = await fetch(url, { headers: { 'Metadata-Flavor': 'Google' } });
  if (!res.ok) throw new Error(`Failed to fetch service account from metadata server: ${res.status}`);
  return res.text();
}

/**
 * Builds a complete VM config object.
 * Returns a fresh object on every call — no shared mutable state, concurrency-safe.
 * serviceAccount is passed in by the caller (fetched once before the zone-fallback loop).
 *
 * Key points for the custom image:
 *   - sourceImage points to the pre-baked custom image (has Docker/gcloud/kubectl)
 *   - No startup-script installation of tools is needed
 *   - GPU VMs use on_host_maintenance=TERMINATE (required for GPUs)
 *   - CPU VMs use MIGRATE (live-migration friendly)
 */
function buildVmConfig({ current, vmName, startupScript, zone, serviceAccount }) {
  const { projectId, region } = CONFIG;
  // gpu:true/false is the canonical way to request a GPU VM.
  // on_host_maintenance is NOT used for this check: CPU VMs also support TERMINATE,
  // so that field is an unreliable indicator of GPU presence.
  const isGpu = current.gpu === true;

  const machineType = isGpu
    ? (current.spec || CONFIG.vm.defaultGpuSpec)
    : (current.spec || CONFIG.vm.defaultCpuSpec);

  // Use the pre-baked custom image; allow per-task override via vm_image field
  const sourceImage = isGpu
    ? `projects/${projectId}/global/images/${current.vm_image || CONFIG.vm.defaultGpuImage}`
    : `projects/${projectId}/global/images/${current.vm_image || CONFIG.vm.defaultCpuImage}`;

  const rawDisk    = isGpu
    ? (current.disk_size_gb || CONFIG.vm.defaultGpuDisk)
    : (current.disk_size_gb || CONFIG.vm.defaultCpuDisk);
  // Enforce minimum disk size — both custom images are ~50 GB
  const minDisk    = isGpu ? CONFIG.vm.minGpuDisk : CONFIG.vm.minCpuDisk;
  const diskSizeGb = String(Math.max(parseInt(rawDisk, 10) || minDisk, minDisk));

  // gpu_type is per-task so different tasks can use different GPU models
  const gpuType = current.gpu_type || CONFIG.vm.defaultGpuType;
  const guestAccelerators = isGpu ? [{
    acceleratorType:  `projects/${projectId}/zones/${zone}/acceleratorTypes/${gpuType}`,
    acceleratorCount: parseInt(current.gpu_count || String(CONFIG.vm.defaultGpuCount), 10) || CONFIG.vm.defaultGpuCount,
  }] : [];

  return {
    kind:        'compute#instance',
    name:        vmName,
    zone:        `projects/${projectId}/zones/${zone}`,
    machineType: `projects/${projectId}/zones/${zone}/machineTypes/${machineType}`,
    displayDevice: { enableDisplay: false },
    metadata: {
      kind:  'compute#metadata',
      items: [{ key: 'startup-script', value: startupScript }],
    },
    tags:  { items: [] },
    disks: [{
      kind:       'compute#attachedDisk',
      type:       'PERSISTENT',
      boot:       true,
      mode:       'READ_WRITE',
      autoDelete: true,
      deviceName: vmName,
      initializeParams: {
        sourceImage,
        diskType:   `projects/${projectId}/zones/${zone}/diskTypes/pd-standard`,
        diskSizeGb,
      },
      diskEncryptionKey: {},
    }],
    canIpForward: false,
    networkInterfaces: [{
      kind:       'compute#networkInterface',
      subnetwork: `projects/${projectId}/regions/${region}/subnetworks/default`,
      accessConfigs: [{
        kind:        'compute#accessConfig',
        name:        'External NAT',
        type:        'ONE_TO_ONE_NAT',
        networkTier: 'PREMIUM',
      }],
      aliasIpRanges: [],
    }],
    description: '',
    labels:      {
      aigear_attempt: binding(current),
      run_id: sanitizeLabelValue(current.run_id),
      pipeline_version: sanitizeLabelValue(current.pipeline_version),
      step_name: sanitizeLabelValue(resolveStepName(current)),
    },
    scheduling: {
      preemptible:       false,
      // GPU VMs must use TERMINATE (live migration is not supported).
      // CPU VMs default to MIGRATE (live-migration friendly).
      onHostMaintenance: isGpu ? 'TERMINATE' : 'MIGRATE',
      automaticRestart:  true,
      nodeAffinities:    [],
    },
    deletionProtection:  false,
    reservationAffinity: { consumeReservationType: 'ANY_RESERVATION' },
    serviceAccounts: [{
      email:  serviceAccount,
      scopes: ['https://www.googleapis.com/auth/cloud-platform'],
    }],
    shieldedInstanceConfig: {
      enableSecureBoot:          false,
      enableVtpm:                true,
      enableIntegrityMonitoring: true,
    },
    confidentialInstanceConfig: { enableConfidentialCompute: false },
    ...(guestAccelerators.length > 0 ? { guestAccelerators } : {}),
  };
}

// ─── Zone Fallback ────────────────────────────────────────────────────────────

function errorText(err) {
  return typeof err === 'string' ? err : JSON.stringify(err.message || err);
}

function isExhaustedError(err) {
  return EXHAUSTED_CODES.some(code => errorText(err).includes(code));
}

function isAlreadyExistsError(err) {
  const msg = errorText(err);
  return msg.includes('alreadyExists') || msg.includes('ALREADY_EXISTS');
}

async function vmExistsInZone(compute, zone, vmName) {
  try {
    await compute.instances.get({
      project:  CONFIG.projectId,
      zone,
      instance: vmName,
    });
    return true;
  } catch (err) {
    if ((err.response?.status ?? err.code) === 404) return false;
    throw err;
  }
}

/**
 * Return the zone where a VM with this name already exists, or null.
 */
async function findExistingVmZone(compute, vmName) {
  for (const z of CONFIG.fallbackZones) {
    if (await vmExistsInZone(compute, z, vmName)) return z;
  }
  return null;
}

/**
 * True when VM creation cannot succeed by switching zones or redelivering Pub/Sub
 * (e.g. custom source image missing from the project).
 */
function isFatalVmError(err) {
  const msg = errorText(err);
  if (isExhaustedError(err)) return false;
  if (/global\/images\//i.test(msg) && /not found|NOT_FOUND/i.test(msg)) return true;
  // GCE can reject insert synchronously with HTTP 400 and no symbolic
  // error code in the SDK message. Never infer this from a transport error.
  if (err?.response?.status === 400 && /initializeParams\.sourceImage/i.test(msg)
      && /global\/images\//i.test(msg) && /referenced image resource cannot be found/i.test(msg)) return true;
  if (!FATAL_VM_ERROR_CODES.some(code => msg.includes(code))) return false;
  // NOT_FOUND for a zone-local accelerator is zone exhaustion, not fatal
  if (msg.includes('acceleratorTypes')) return false;
  return /global\/images\//i.test(msg) || /sourceImage|source image/i.test(msg);
}

/**
 * Poll the insert operation briefly so fatal errors (e.g. missing custom image)
 * are caught before acking Pub/Sub, without waiting for the full VM boot.
 *
 * @returns {{ exhausted?: true, pending?: true }}
 */
async function waitForInsertOperation(compute, zone, operation) {
  const deadline = Date.now() + INSERT_OPERATION_WAIT_MS;

  while (operation.status !== 'DONE' && Date.now() < deadline) {
    await sleep(2000);
    const opRes = await compute.zoneOperations.get({
      project:   CONFIG.projectId,
      zone,
      operation: operation.name,
    });
    operation = opRes.data;
  }

  if (operation.status === 'DONE' && operation.error) {
    const opErr = JSON.stringify(operation.error);
    if (isFatalVmError(opErr)) {
      throw new Error(`Fatal VM error (non-retryable): ${opErr}`);
    }
    if (isExhaustedError(opErr)) {
      return { exhausted: true };
    }
    throw new Error(`VM operation failed: ${opErr}`);
  }

  if (operation.status !== 'DONE') {
    console.log(`VM insert still running in zone ${zone}, acking Pub/Sub early.`);
    return { pending: true, targetId: operation.targetId };
  }

  return { targetId: operation.targetId };
}

/**
 * Tries each fallback zone in order until the VM is created.
 * serviceAccount is resolved once before the loop to avoid redundant metadata calls.
 *
 * @param {object}   authClient
 * @param {Function} configFactory  (zone, serviceAccount) => vmConfig
 * @param {string}   vmName
 * @returns {Promise<{zone: string, operationPending: boolean, deduplicated: boolean}>}
 */
async function createVMWithFallback(authClient, configFactory, vmName, identity, logContext = {}) {
  const compute        = google.compute({ version: 'v1', auth: authClient });
  const serviceAccount = await getRuntimeServiceAccount();
  await writeCloudFunctionLog({
    event: 'runtime_service_account_resolved',
    message: 'runtime_service_account_resolved',
    task: logContext,
    extra: { service_account_email: serviceAccount },
  });

  const existingZone = await findExistingVmZone(compute, vmName);
  if (existingZone) {
    await writeCloudFunctionLog({
      event: 'vm_already_exists',
      message: 'vm_already_exists',
      task: { ...logContext, zone: existingZone, instance_name: vmName },
      extra: {
        operation_pending: false,
        deduplicated: true,
      },
    });
    console.log(`VM ${vmName} already exists in zone ${existingZone}, skipping insert.`);
    throw new OperationIncomplete('Existing VM requires dispatch verification');
  }

  for (const z of CONFIG.fallbackZones) {
    await writeCloudFunctionLog({
      event: 'vm_zone_attempt',
      message: 'vm_zone_attempt',
      task: { ...logContext, zone: z },
    });
    const zonedConfig = configFactory(z, serviceAccount);

    try {
      const response = await compute.instances.insert({
        project:     CONFIG.projectId,
        zone:        z,
        requestId: insertRequestId(identity, z),
        requestBody: zonedConfig,
      });

      const operation = response.data;
      await writeCloudFunctionLog({
        event: 'vm_creation_started',
        message: 'vm_creation_started',
        task: { ...logContext, zone: z, instance_name: zonedConfig.name },
        extra: { operation_name: operation.name },
      });

      const waitResult = await waitForInsertOperation(compute, z, operation);
      if (waitResult.exhausted) {
        await writeCloudFunctionLog({
          event: 'vm_zone_exhausted',
          message: 'vm_zone_exhausted',
          severity: 'WARNING',
          task: { ...logContext, zone: z },
        });
        continue;
      }

      await writeCloudFunctionLog({
        event: 'vm_created_in_zone',
        message: 'vm_created_in_zone',
        task: { ...logContext, zone: z, instance_name: zonedConfig.name },
        extra: {
          operation_pending: Boolean(waitResult.pending),
          deduplicated: false,
        },
      });

      console.log(
        `VM creation ${waitResult.pending ? 'started' : 'completed'} in zone ${z}, name: ${zonedConfig.name}, operation: ${operation.name}`,
      );
      return { zone: z, operationPending: Boolean(waitResult.pending), deduplicated: false,
        operation: operation.name, instanceId: waitResult.targetId ? String(waitResult.targetId) : null };

    } catch (err) {
      if (isAlreadyExistsError(err)) {
        await writeCloudFunctionLog({
          event: 'vm_already_exists',
          message: 'vm_already_exists',
          task: { ...logContext, zone: z, instance_name: zonedConfig.name },
          extra: {
            operation_pending: false,
            deduplicated: true,
          },
        });
        console.log(`VM ${zonedConfig.name} already exists in zone ${z}, checking identity.`);
        throw new OperationIncomplete('Concurrent VM requires dispatch verification');
      }
      if (isFatalVmError(err)) {
        throw err;
      }
      if (isExhaustedError(err)) {
        await writeCloudFunctionLog({
          event: 'vm_zone_exhausted',
          message: 'vm_zone_exhausted',
          severity: 'WARNING',
          task: { ...logContext, zone: z },
          extra: { exhausted_error: err.message || String(err) },
        });
        continue;
      }
      throw err;
    }
  }

  throw Object.assign(new Error('All zones exhausted, no resources available.'), { definitelyNotStarted: true });
}

// ─── Main ─────────────────────────────────────────────────────────────────────

export async function lookupDispatch(compute, executor, identity) {
  const { vm_name: instance, project, zones } = executor;
  let receipt;
  for (const zone of zones) {
    let vm;
    try { ({ data: vm } = await compute.instances.get({ project, zone, instance })); }
    catch (err) { if ((err.response?.status ?? err.code) === 404) continue; throw err; }
    const target = '/projects/' + project + '/zones/' + zone + '/instances/' + instance;
    if (receipt || !vm.id || !vm.selfLink?.endsWith(target)
        || vm.labels?.aigear_attempt !== binding(identity)) throw new OperationIncomplete('VM identity conflict');
    const { data } = await compute.zoneOperations.list({ project, zone, filter: 'targetId = ' + vm.id });
    const ops = (data.items || []).filter(op => op.operationType === 'insert' && op.status === 'DONE'
      && op.clientOperationId === insertRequestId(identity, zone)
      && !op.error && op.targetLink === vm.selfLink && String(op.targetId) === String(vm.id) && op.name);
    if (data.nextPageToken || ops.length !== 1) throw new OperationIncomplete('Unverified create operation');
    receipt = { zone, instanceId: String(vm.id), operation: ops[0].name, deduplicated: true };
  }
  if (!receipt) throw new OperationIncomplete('VM creation outcome unknown');
  return receipt;
}

export function insertRequestId(identity, zone) {
  // Bind the GCE operation to this attempt even if a replacement copies the VM labels.
  const id = requestDigest(['insert', zone, identity.pipeline_version, identity.run_id,
    identity.step_name, identity.step_attempt_token]);
  return [id.slice(0, 8), id.slice(8, 12), '4' + id.slice(13, 16),
    '8' + id.slice(17, 20), id.slice(20, 32)].join('-');
}

function binding(task) {
  return requestDigest([task.pipeline_version, task.run_id, task.step_name, task.step_attempt_token]).slice(0, 48);
}

const taskFields = new Set(['disk_size_gb', 'docker_image', 'env', 'gke_cluster', 'gke_zone',
  'gpu', 'gpu_count', 'gpu_type', 'model_class_path', 'pipeline_version', 'project_name',
  'spec', 'step_name', 'venv', 'vm_image', 'vm_name', 'train_bucket', 'release_bucket', 'scope',
  'expected_steps', 'input_version', 'training_step', 'input_sources', 'external_inputs']);

export function validateQueue(tasks) {
  validateEnvelope(tasks);
  const first = tasks[0];
  const steps = tasks.map(item => item.step_name);
  if (new Set(steps).size !== steps.length || (first.scope === 'single' && tasks.length !== 1)) {
    throw new ExecutionConflict('Invalid queue scope or duplicate steps');
  }
  for (const item of tasks) {
    validateTask(item);
    buildPipelineCommand(item);
    const native = item.step_name === 'model_service';
    if (typeof item.vm_name !== 'string' || !/^[a-z][a-z0-9-]{0,49}$/.test(item.vm_name)
        || typeof item.docker_image !== 'string' || /\s/.test(item.docker_image)
        || Object.keys(item).some(key => !taskFields.has(key))
        || ['scope', 'pipeline_version', 'project_name', 'train_bucket', 'training_step', 'input_version']
          .some(key => item[key] !== first[key])
        || requestDigest(item.input_sources ?? {}) !== requestDigest(first.input_sources ?? {})
        || (item.input_sources !== undefined && (!item.input_sources || typeof item.input_sources !== 'object'
          || Array.isArray(item.input_sources) || Object.entries(item.input_sources).some(([k,v]) => !k || typeof v !== 'string' || !v)))
        || (item.external_inputs !== undefined && (!Array.isArray(item.external_inputs)
          || item.external_inputs.some(k => typeof k !== 'string' || !k)))
        || requestDigest(item.expected_steps) !== requestDigest(first.expected_steps)
        || (!native && !item.expected_steps.includes(item.step_name))
        || native !== Boolean(item.model_class_path)
        || (native && (!item.gke_cluster || !item.gke_zone))
        || ['vm_name', 'docker_image', 'training_step', 'input_version', 'train_bucket', 'release_bucket',
            'step_name', 'pipeline_version', 'model_class_path', 'project_name', 'gke_cluster', 'gke_zone']
          .some(key => key in item && (typeof item[key] !== 'string' || !item[key].trim()))) {
      throw new ExecutionConflict('Invalid managed queue');
    }
  }
  return steps;
}

export async function processManagedMessage(payload, auth, { seal, reconcileFailure, createVM, store,
    publication, key, lookupVM } = {}) {
  if (typeof seal !== 'function') throw new Error('A run sealing callback is required');
  validateEnvelope(payload);
  const identity = payload.asset_context;
  const tasks = identity ? payload.next_tasks ?? [] : payload;
  const task = tasks[0];
  const context = identity ?? task;
  const steps = tasks.length ? validateQueue(tasks) : [];
  const protocol = new CloudRunProtocol(store || new GCSManifestStore(google, auth,
    context.train_bucket, context.pipeline_version));
  store = protocol.store;
  protocol.observe = async (manifest, event, archive_status) => {
    const run = manifest.execution;
    const failure = event === 'managed_run_failed';
    const stage = payload.failure_stage || 'vm_create';
    await writeCloudFunctionLog({ event, message: event, severity: failure ? 'ERROR' : 'INFO',
      task: { pipeline_version: manifest.pipeline_version, project_name: context.project_name,
        run_started_at_utc: run.run_started_at, run_id: run.run_id },
      extra: { requested_steps: manifest.runtime.requested_steps, committed_steps: run.committed_steps, archive_status,
        ...(failure ? { failure_stage: stage, failure_layer: stage === 'pipeline_step' ? 'pipeline' : 'infrastructure',
          failed_step: run.current_step } : {}) } });
  };
  const dispatch = { ...task, runtime_message: task, runtime_project: CONFIG.projectId,
    runtime_zones: CONFIG.fallbackZones };
  if (identity) {
    const { manifest } = await store.read();
    const run = manifest.execution, plan = manifest.runtime;
    if (!run || !plan || identity.run_id !== run.run_id || identity.owner_token !== run.owner_token
        || identity.pipeline_version !== manifest.pipeline_version
        || Date.parse(identity.run_started_at_utc) !== Date.parse(run.run_started_at)
        || (store.bucket && store.bucket !== identity.train_bucket)) {
      throw new ExecutionConflict('Invalid callback identity');
    }
    if (payload.error) {
      if (run.committed_steps.includes(identity.step_name)) throw new ExecutionConflict('Late failure');
      return protocol.terminal(identity, false, seal, reconcileFailure);
    }
    const index = plan.requested_steps.indexOf(identity.step_name);
    if (index < 0 || !run.committed_steps.includes(identity.step_name)
        || requestDigest(plan.step_digests.slice(index + 1)) !== requestDigest(tasks.map(requestDigest))) {
      throw new ExecutionConflict('Incomplete or modified successor queue');
    }
    if (!tasks.length) return protocol.terminal(identity, true, seal);
    if (run.current_step !== identity.step_name && (run.previous_step_name !== identity.step_name
        || run.previous_step_attempt_token !== identity.step_attempt_token || run.current_step !== task.step_name)) {
      throw new ExecutionConflict('Stale predecessor');
    }
    Object.assign(dispatch, { run_id: run.run_id, run_started_at_utc: run.run_started_at });
  } else {
    if (!publication?.id || !Number.isFinite(Date.parse(publication.time))) {
      throw new ExecutionConflict('Missing trusted publication identity');
    }
    const digest = requestDigest(tasks);
    const pinned = tasks.every(item => /@sha256:[0-9a-f]{64}$/.test(item.docker_image)
      && item.input_version && !/^(latest|head|master|main)$/i.test(item.input_version.trim()));
    if (key !== undefined && (!pinned || typeof key !== 'string' || !key.trim())) {
      throw new ExecutionConflict('A business key requires fixed images and input');
    }
    const ref = requestDigest(key === undefined ? ['publication', publication.id] : ['business', key]);
    const plan = dispatch.runtime_plan = { queue: pinned ? tasks : [], scope: task.scope, requested_steps: steps,
      attempt_no: 0, digest, request_ref: ref, step_digests: tasks.map(requestDigest),
      versions: task.input_version ? { input_version: task.input_version, sources: task.input_sources ?? {},
        required_inputs: Object.fromEntries(tasks.filter(t => t.external_inputs).map(t => [t.step_name, t.external_inputs])) } : null };
    const path = 'runtime/' + task.pipeline_version + '/requests/' + ref + '.json';
    // Reject corrupt workspaces before creating even an idempotency record.
    // dispatch() still re-reads and fences the actual reservation with CAS.
    const { manifest } = await store.read();
    const record = await store.createRecord(path, { digest,
      run_id: requestDigest([task.train_bucket, task.pipeline_version, publication.id]).slice(0, 16),
      started_at: new Date(publication.time).toISOString() });
    if (record.digest !== digest) throw new ExecutionConflict('Conflicting request digest');
    const current = manifest.execution;
    if (current?.run_id === record.run_id) {
      if (manifest.runtime?.request_ref !== ref || manifest.runtime.digest !== digest) {
        throw new ExecutionConflict('Request identity mismatch');
      }
      if (['failed', 'succeeded'].includes(current.status)) await protocol.archive(manifest);
      if (current.current_step !== task.step_name || !['waiting', 'running'].includes(current.status)
          || current.terminal_status) {
        return { run_id: current.run_id, status: current.status };
      }
    } else {
      const historical = await store.summary(record.run_id);
      if (historical) {
        if (historical.run_id !== record.run_id) throw new ExecutionConflict('Invalid history identity');
        return canonicalSummary(historical);
      }
    }
    Object.assign(dispatch, { run_id: record.run_id, run_started_at_utc: record.started_at });
  }
  return dispatchManagedTask(protocol, dispatch, identity, async (reserved, suffix) => {
    delete reserved.runtime_plan;
    delete reserved.runtime_message;
    delete reserved.runtime_project;
    delete reserved.runtime_zones;
    let insertStarted = false;
    try {
      if (createVM) {
        insertStarted = true;
        return await createVM(reserved, suffix);
      }
      validateTask(reserved);
      const startupScript = buildStartupScript({
        dockerImage: reserved.docker_image, gpuFlag: reserved.gpu === true ? '--gpus all' : '',
        pipelineCommand: buildPipelineCommand(reserved),
        yamlPathInImage: reserved.model_class_path ? modelClassPathToYaml(reserved.model_class_path, reserved.env || 'staging') : '',
        nextMessage: JSON.stringify(tasks.slice(1)), topicName: CONFIG.topicName,
        gkeCluster: reserved.gke_cluster || '', gkeZone: reserved.gke_zone || '',
        runId: reserved.run_id, runStartedAtUtc: reserved.run_started_at_utc,
        pipelineVersion: reserved.pipeline_version, projectName: reserved.project_name || '',
        stepName: reserved.step_name, assetContext: { ...reserved, gke_project: CONFIG.projectId },
      });
      const vmName = `${reserved.vm_name}-${suffix}`;
      insertStarted = true;
      return await createVMWithFallback(auth, (zone, serviceAccount) => buildVmConfig({
        current: reserved, vmName, startupScript, zone, serviceAccount,
      }), vmName, reserved, buildRunLogFields(reserved));
    } catch (err) {
      const rejected = !insertStarted || isFatalVmError(err) || err.definitelyNotStarted === true;
      const event = rejected ? 'managed_vm_dispatch_failed' : 'managed_vm_dispatch_unconfirmed';
      await writeCloudFunctionLog({ event, message: event, severity: 'ERROR', task: reserved,
        extra: { failure_layer: 'infrastructure', failure_stage: 'vm_create', error_type: err.constructor.name } });
      if (rejected) {
        return protocol.terminal(reserved, false, seal, reconcileFailure);
      }
      throw err;
    }
  }, lookupVM ?? ((executor, identity) => lookupDispatch(google.compute({ version: 'v1', auth }), executor, identity)));
}

functions.cloudEvent('cronjobProcessPubSub', async cloudEvent => {
  try {
    return await handlePublication(cloudEvent);
  } catch (error) {
    const event = error instanceof ExecutionConflict ? 'managed_request_rejected' : 'managed_transition_unconfirmed';
    await writeCloudFunctionLog({ event, message: event, severity: 'ERROR',
      extra: { failure_stage: event === 'managed_request_rejected' ? 'validation' : 'dispatch_or_finalize',
        failure_layer: 'infrastructure', request_id: cloudEvent.id, error_type: error.constructor.name } });
    throw error;
  }
});

async function handlePublication(cloudEvent) {
  const message = cloudEvent.data.message;
  const payload = JSON.parse(Buffer.from(message.data, 'base64').toString());
  validateEnvelope(payload);
  const context = payload.asset_context ?? payload[0];
  const auth = new google.auth.GoogleAuth({ scopes: ['https://www.googleapis.com/auth/cloud-platform'] });
  const client = await auth.getClient();
  const store = new GCSManifestStore(google, client, context.train_bucket, context.pipeline_version);
  return processManagedMessage(payload, client, { store,
    publication: { id: message.messageId || cloudEvent.id, time: getPublishTimeIso(cloudEvent) },
    key: message.attributes?.idempotency_key,
    seal: manifest => sealSnapshots(store, manifest),
    reconcileFailure: identity => reconcileStoppedStep(store, identity,
      async () => payload.worker_stopped === true && Number.isInteger(payload.command_exit_code)) });
}
