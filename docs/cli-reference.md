# CLI Reference

This reference describes the entry points in the current checkout. Install the [`aigear` package](dependency-management.md#start-a-project) in the environment where you run these commands. Check that the installed version supports the commands you plan to use.

| Command | Description |
|---|---|
| `aigear-init` | Initialize a new project scaffold |
| `aigear-infra` | Provision buckets, IAM, Pub/Sub and other infrastructure. Manage jobs with `aigear-scheduler` |
| `aigear-task` | Run workflows, inspect or recover runs, and start a gRPC model service |
| [`aigear-assets`](asset-management.md#model-release) | Manage releases and preview or execute training trash purge. See [JSON error codes and repair procedures](asset-management.md#diagnose-a-failed-delivery) |
| `aigear-scheduler` | Create a Cloud Scheduler job for pipeline steps |
| `aigear-image` | Build and optionally push Docker images to Artifact Registry |
| `aigear-model` | Generate YAML and manage the lifecycle of a gRPC model service (deploy, update, delete, status) |
| `aigear-env-schema` | Auto-generate a Pydantic schema from `env.json` |
| `aigear-kms-env` | Encrypt or decrypt `env.json` using Cloud KMS |
| `aigear-logs` | Discover pipeline runs and query Cloud Logging by `run_id` |

---

### `aigear-init`

Initialize a project directory with templates for pipeline and model service containers.

```
aigear-init [--name NAME] [--pipeline_versions VERSIONS] [--dev]
```

| Argument | Default | Description |
|---|---|---|
| `--name` | `template_project` | Project name (used as the directory name) |
| `--dev` | off | Skip automatic locking for [development and testing](dependency-management.md#development-and-testing-only). |
| `--pipeline_versions` | `pipeline_version_1` | Comma-separated pipeline version names, e.g. `v1,v2` |

For a new project, install the published package and run the standard initializer.

```sh
python -m pip install -U aigear
aigear-init --name my_project --pipeline_versions v1,v2
```

A stable CLI pins its own `aigear` version in the new workspace. A local or
prerelease CLI leaves the dependency unpinned so uv can resolve a published
release. Initialization preserves existing manifests and runs
`uv lock --project uv_env` when the lock is missing. If locking fails, the CLI
exits with status 1 and keeps the generated files for a retry.

`--dev` takes no path. It skips automatic locking and adds commented source
examples to a new workspace. See [package selection and compatibility](dependency-management.md#choose-an-aigear-source)
before locking a development project.

The sample configuration contains one entry per requested version. Both Compose
commands default to the first. Names accept ASCII letters, digits, underscores
and hyphens with no leading hyphen. When adding directories to an existing
project, edit the existing configuration yourself.

> **Git pre-commit hook** — `aigear-init` installs a hook in `.git/hooks/` and preserves existing hooks. It rejects `env.json` in the Git index even if the file was force-added. When a local `env.json` exists, the hook uses Python to read `aigear.gcp.kms.on`. If enabled, it requires a nonempty `kms/<environment>/<environment>-env.bin` at least as recent as `env.json`. Stage the encrypted file after generation.

---

### `aigear-infra`

Read `env.json` and manage all defined GCP resources (buckets, Pub/Sub topics, Cloud Function, Artifact Registry, KMS, Cloud Build trigger, GKE cluster, service accounts, etc.).

```
aigear-infra {--create | --update | --delete | --status}
```

| Argument | Description |
|---|---|
| `--create` | Initialize GCP infrastructure resources. |
| `--update` | Update the Cloud Build trigger and Kubernetes node settings, and check the training bucket for conflicting lifecycle rules. Resources that do not support update are skipped with a log message. |
| `--delete` | Delete GCP infrastructure resources (see deletion phases below). Note: Cloud KMS keyrings cannot be deleted (a GCP platform limitation); key versions are scheduled for destruction but the keyring itself persists. |
| `--status` | Query and display the live state of all GCP infrastructure resources (including Eventarc Pub/Sub trigger when applicable). |

**`--create`** runs in three ordered phases:

| Phase | Resources | Mode |
|---|---|---|
| 1 | Service Account + IAM bindings | Sequential (must be first) |
| 2 | Buckets, Artifact Registry, Pub/Sub topic, KMS, Cloud Build, Pre-VM Image, Kubernetes, Cloud Function (deploy only, no Pub/Sub trigger) | **Parallel** |
| 3 | Eventarc Pub/Sub trigger | Sequential (requires Pub/Sub topic **and** Cloud Function from Phase 2) |

Phase 3 runs only when **both** `gcp.pub_sub.on` and `gcp.cloud_function.on` are `true`. The trigger creates the Pub/Sub **subscription** that delivers topic messages to the function (per [Cloud Run Pub/Sub triggers](https://cloud.google.com/run/docs/triggering/pubsub-triggers#gcloud)). Aigear sets the push subscription **ack deadline to 300s** and **minimum retry backoff to 60s** (Eventarc defaults are ~10s, which causes duplicate Cloud Function invocations during VM insert). **`aigear-infra --update`** re-applies these settings when the trigger already exists.

**`--delete`** runs in reverse order:

| Phase | Resources | Mode |
|---|---|---|
| 1 | Eventarc Pub/Sub trigger (if both `pub_sub` and `cloud_function` enabled), then Cloud Function | Sequential |
| 2 | Buckets, Artifact Registry, Pub/Sub topic, KMS, Cloud Build, Pre-VM Image, Kubernetes | **Parallel** |
| 3 | Service Account | Sequential (last) |

Pub/Sub topic deletion removes any remaining subscriptions on that topic before the topic itself is deleted.

- Cloud Function and GKE deletion waits for completion before service account deletion. The wait limits are 600 seconds for Cloud Function and 1800 seconds for GKE. A timeout means completion is unconfirmed and the cleanup is reported as failed.
- If Eventarc deletion fails, Cloud Function and Pub/Sub topic deletion are blocked. Other independent cleanup continues. Any failed, blocked, or incomplete cleanup retains the service account and appears in the final summary.
- Each resource's `on` flag controls whether it is managed. Disabled resources are skipped. Eventarc is managed only when both `pub_sub.on` and `cloud_function.on` are enabled; cleanup does not scan the project for other dependencies.
- Creation skips existing resources while re-applying required settings and IAM bindings. Deletion skips resources confirmed to be absent. Permission errors, timeouts, and other query failures are reported as errors.
- Preflight checks verify gcloud availability, an active account, and the configured project. Login and project changes are rechecked before resource operations start. Login has a 300-second timeout; other preflight commands have a 30-second timeout.
- `--create`, `--update`, and `--delete` exit with code **0** on success and **1** on any operation or preflight failure, including blocked phases. Independent steps continue where possible so the summary includes their results. Invalid arguments retain argparse's exit code **2**.
- `--status` reports `EXISTS`, `NOT_FOUND`, `PARTIAL`, or `ERROR`. A KMS keyring without its configured key is `PARTIAL` and counts toward the partial-resource total. Per-resource query errors appear in the table; the status query itself keeps its existing exit-code behavior.
- If the GCP default subnet is not yet ready, Pre-VM Image creation makes up to 5 attempts per zone with a 30-second wait between attempts, then tries the next fallback zone (`a`, `b`, `c`). Capacity exhaustion moves directly to the next zone; unrelated errors propagate.
- Use a provisioning identity with permissions for the configured resources and IAM bindings. Check the selected project before applying changes.
- Existing Cloud Function source is not redeployed: `--create` re-applies timeout and invoker permissions, while `--update` skips function updates. To deploy revised source, follow [the explicit redeployment procedure](troubleshooting-logs.md#redeploy-existing-cloud-function-source).

---

### `aigear-task`

Run a pipeline step or start a gRPC model service. The step module path and model class path are resolved automatically from `env.json`.

```
aigear-task <subcommand> [options]
```

#### Subcommand: `workflow`

Run the configured Python workflow in order. Use `--step` for one explicitly selected step. Both paths create a Runtime V2 plan and archive a terminal result. A managed worker claims its reserved attempt.

```bash
aigear-task workflow --version VERSION [--step STEP_NAME] [--idempotency-key BATCH]
aigear-task status --version VERSION [--run-id RUN_ID] [--json]
aigear-task history --version VERSION [--limit 20] [--before RUN_ID] [--json]
aigear-task inspect --version VERSION [--apply] [--json]
aigear-task recover --version VERSION --run-id RUN_ID [--verify-deployment] [--dry-run | --apply --plan-id PLAN_ID] [--json]
aigear-task resume --version VERSION --run-id RUN_ID [--dry-run | --apply --plan-id PLAN_ID] [--json]
```

Ordinary runs accept floating image tags and require no input version. Local business keys require a fixed `AIGEAR_RUNTIME_REVISION` and `AIGEAR_INPUT_VERSION`. Reusing a key with a different plan fails. Start a new batch to retrain after failure.

Inspect the allowed actions and blockers before applying a preview. Replace `--dry-run` with `--apply --plan-id PLAN_ID` on the same command. Recovery can finish cleanup or repair an archive. Resume requires matching immutable inputs and code or a verified cloud queue. Deployment verification checks existing resources without repeating the deployment. A new preview is required after a workspace generation or deployment resource changes.

`inspect` performs one check. It is read-only by default. An external caller must invoke `inspect --apply` with `runtime.auto_recover=true` to allow automatic archive repair, finalization or dispatch of a verified cloud successor. The setting creates no timer. An interrupted model fit, an uncertain deployment and a pending model publication need separate investigation. See [recovery decisions](troubleshooting-logs.md#recover-an-interrupted-run).

#### Subcommand: `grpc`

Start a gRPC model serving server. The model class path is resolved from `env.json`.

```
aigear-task grpc --version VERSION
```

| Argument | Description |
|---|---|
| `--version` | Pipeline version (e.g., `logistic_regression`) |

---

### `aigear-assets`

Use the Run ID of a sealed pipeline snapshot or the asset ID returned by a manual import. Release status and resume take the delivery operation ID. A task Run ID and a delivery operation ID serve different purposes.

```text
aigear-assets register-to-release-gcs --version VERSION [--asset-id ID] [--extra-file PATH] [--path PREFIX] [--dry-run] [--expected-plan-id PLAN_ID] [--json]
aigear-assets rollback --version VERSION [--path PREFIX] [--dry-run] [--expected-plan-id PLAN_ID] [--json]
aigear-assets status --version VERSION --operation-id OP_ID [--json]
aigear-assets resume --version VERSION --operation-id OP_ID [--json]
aigear-assets purge-trash --version VERSION --older-than-days DAYS [--execute] [--json]
```

Preview publication and rollback with `--dry-run` before writing. Repeat `--extra-file` for each required preprocessing file. Trash purge defaults to preview and requires `--execute` for deletion. See the [model release guide](asset-management.md#model-release) for selection, rollback and interrupted delivery.

---

### `aigear-scheduler`

Manage Cloud Scheduler jobs that trigger pipeline steps via Pub/Sub.

```
aigear-scheduler <command> --version VERSION [--step_names STEPS] [--scope full|single] [--env ENV]
```

| Command | `--step_names` required | Description |
|---|---|---|
| `--create` | yes | Create a new scheduler job (skips if already exists) |
| `--update` | yes | Update schedule and message body of an existing job |
| `--delete` | — | Delete the scheduler job |
| `--status` | — | Print the current status of the scheduler job |
| `--list` | — | List scheduler jobs filtered by name |
| `--run` | — | Manually trigger the scheduler job immediately |
| `--pause` | — | Pause the scheduler job (stops automatic execution) |
| `--resume` | — | Resume a paused scheduler job |

| Argument | Default | Description |
|---|---|---|
| `--version` | — | Pipeline version (required for all commands) |
| `--step_names` | — | Required for `--create` and `--update`. List unique steps in execution order, e.g. `fetch_data,preprocessing,training`. Omit spaces around commas because the CLI preserves whitespace. |
| `--scope` | `full` | Create and update only. Use `single` for one explicit step. A one-step full pipeline retains `full`. |
| `--env` | `staging` | Deployment environment for model service: `staging` or `production` |

> **Automation warning** — If you omit `--version` on any command or `--step_names` on create or update, the CLI prints `Missing required argument` and exits with code 0 without performing the operation. Validate these arguments in scripts and check the resulting job with `--status`.

If you request `model_service` while `model_service.release` is false or unset, the scheduler logs a warning and skips that step. If no steps remain, job creation or update fails with `Scheduler queue is empty`.

**Examples**

```bash
# Include preprocessing so training can read features from this run.
steps=fetch_data,preprocessing,training,model_service
aigear-scheduler --create --version logistic_regression --step_names "$steps" --env staging

# Refresh an existing job after changing configuration or deployment images.
aigear-scheduler --update --version logistic_regression --step_names "$steps" --env staging

# Trigger an immediate run without waiting for the cron schedule
aigear-scheduler --run --version logistic_regression

# Pause / resume
aigear-scheduler --pause  --version logistic_regression
aigear-scheduler --resume --version logistic_regression
```

Job name, schedule and timezone come from the pipeline scheduler block. The topic comes from `aigear.gcp.pub_sub.topic_name`. Create and update generate the same ordered task array. The scheduler includes `model_service` only when requested and `model_service.release` is true. Regenerate older jobs so the deployment message carries `release_bucket`. Selecting `--env` chooses the YAML inside the service image. Generate that file before building the image. Verify the stored job before triggering it. Recurring jobs use each publication identity for deduplication.

---

### `aigear-image`

When building a generated Dockerfile, Aigear checks for all three Workspace
TOML files and `uv_env/uv.lock` in the build context. It validates member
declarations, the shared dependency and its workspace source, the selected
package and Python constraints against the pinned base image. The container runs
`uv sync --locked` to reject stale locks. See [Dependency management](dependency-management.md).

Manage the full lifecycle of Docker images for the pipeline (`Dockerfile.pl`) and model service (`Dockerfile.ms`): build, delete, or re-tag locally and optionally sync to Artifact Registry.

```
aigear-image {--create | --delete | --clear | --retag}
             [--push]
             [--dockerfile_path PATH] [--build_context DIR]
             [--is_service] [--all]
             [--src_tag TAG] [--target_tag TAG]
```

One action (`--create`, `--delete`, `--clear`, `--retag`) is required. `--create` also requires at least one of `--dockerfile_path PATH` or `--all`; omitting both exits with code **2** before building. When both are provided, `--all` takes precedence. Other actions do not require either scope argument. `--push` syncs the operation to Artifact Registry after the local step succeeds.

**Actions (mutually exclusive)**

| Argument | Description |
|---|---|
| `--create` | Build the Docker image locally |
| `--delete` | Remove the configured local image tag. With `--push`, also delete the **remote image version and all tags pointing to its digest** in Artifact Registry. |
| `--clear` | Force-remove all local image IDs found under the selected image name. This can also remove tags in **other repositories** that share those IDs. Then run `docker image prune -f` to remove dangling images across the host. With `--push`, also delete **all versions and tags** of the selected image in Artifact Registry. |
| `--retag` | Tag an existing local image with a new tag (requires `--src_tag` and `--target_tag`) |

**Scope modifiers**

| Argument | Default | Description |
|---|---|---|
| `--all` | `false` | Operate on both `Dockerfile.pl` (pipeline) and `Dockerfile.ms` (service) in one command |
| `--dockerfile_path` | `None` | Path to a specific Dockerfile. `Dockerfile.ms` automatically implies `--is_service`; `Dockerfile.pl` implies pipeline |
| `--is_service` | `false` | Target the model service image. Ignored when `--dockerfile_path` is `Dockerfile.pl` or `Dockerfile.ms` (inferred automatically) |
| `--build_context` | `.` | Docker build context directory (used with `--create`) |

**Remote sync**

| Argument | Description |
|---|---|
| `--push` | After the local operation succeeds, apply the corresponding action in Artifact Registry. Both `--delete` and `--clear` delete remote images with `--delete-tags`. Review the deletion scope above before running either command. |

**Re-tag arguments**

| Argument | Description |
|---|---|
| `--src_tag` | Source tag (required with `--retag`) |
| `--target_tag` | Destination tag (required with `--retag`) |

**Scope resolution (without `--all`)**

| `--dockerfile_path` | `--is_service` | Target |
|---|---|---|
| `Dockerfile.ms` | any | service image |
| `Dockerfile.pl` | any | pipeline image |
| custom path | `false` (default) | pipeline image |
| custom path | `true` | service image |
| omitted (except `--create`) | `false` (default) | pipeline image |
| omitted (except `--create`) | `true` | service image |

Use `--create --dockerfile_path Dockerfile.pl`, `--create --dockerfile_path Dockerfile.ms`, or `--create --all` to build. `--is_service` alone does not satisfy the build scope requirement. `--push` requires an action; to push an already-built image without rebuilding, authenticate Docker and run `docker push <full-image-path>:<tag>` directly. Image operation failures retain their error output and exit with code **1**. With `--all`, both images are processed; the command exits with code **1** if either operation fails.

---

### `aigear-model`

Manage the full lifecycle of a gRPC model service: generate the Kubernetes deployment YAML, deploy, update, delete, or check status. Works with local Kubernetes (Docker Desktop) and GCP (staging / production). The model class path is resolved automatically from `env.json`.

```
aigear-model --version VERSION {--local | --staging | --production}
             {--yaml | --deploy | --update | --delete | --status}
             [--service_ports PORTS] [--replicas N] [--port PORT]
```

**Environment (required, mutually exclusive)**

| Argument | Description |
|---|---|
| `--local` | Target local Kubernetes (Docker Desktop) |
| `--staging` | Target GCP staging environment |
| `--production` | Target GCP production environment |

**Operation (required, mutually exclusive)**

| Argument | Description |
|---|---|
| `--yaml` | Generate (or overwrite) the deployment YAML file and exit |
| `--deploy` | Create the YAML if it does not yet exist, then deploy the service |
| `--update` | Create the YAML if it does not yet exist, then re-apply with any new parameters |
| `--delete` | Switch to the target context and delete the service deployment |
| `--status` | Switch to the target context and show the current deployment status |

**Optional parameters**

| Argument | Default | Description |
|---|---|---|
| `--version` | — | Pipeline version (required for all operations) |
| `--service_ports` | `model_service.grpc.port` or `50051` | Prediction port in the manifest. Match the server configuration. |
| `--replicas` | `1` | Number of service replicas |
| `--port` | `50051` | External service port |

> **Manifest regeneration** — A deploy or update reuses an existing manifest unless you supply `--service_ports`, `--replicas` or `--port`. The `--yaml` command always overwrites the file. Preserve custom edits and review the diff after changing probe or discovery settings.

The generator defaults to the prediction port for gRPC probes. Configure `health_port` for a dedicated listener and `round_robin` for an additional headless Service. The [gRPC settings](configuration.md#331-grpc-configuration-model_servicegrpc) distinguish the template from the sklearn configuration.

`--version` is required for every operation. Omitting it exits with code **2** before YAML generation or Kubernetes operations. Deployment, update, deletion, and status operations proceed only after the local or GCP context-switch command succeeds; a nonzero exit or timeout aborts the operation. A subsequent kubectl apply, delete, or status failure (including timeout) is logged at ERROR level and raises a `RuntimeError`; the CLI exits with a nonzero code. Nonzero command exits include stdout and stderr in the error message.

When `model_service.model_class_path` is configured, YAML is generated in the model module directory and includes `aigear-task grpc --version VERSION` as the container command (using `venv_ms` when configured). If the class path or the entire `model_service` section is omitted, YAML is generated at the project root as `grpc_deployment_<environment>.yaml`, without container `command` or `args`. In that case, the image must provide its own working startup configuration (`ENTRYPOINT`/`CMD`); YAML generation alone does not ensure a gRPC service will start.

**Examples**

```bash
# Generate YAML for local environment
aigear-model --version logistic_regression --local --yaml

# Deploy to local Kubernetes (creates YAML if absent)
aigear-model --version logistic_regression --local --deploy

# Update with a new replica count (overwrites YAML automatically)
aigear-model --version logistic_regression --staging --update --replicas 3

# Check deployment status on GCP production
aigear-model --version logistic_regression --production --status

# Delete the local deployment
aigear-model --version logistic_regression --local --delete
```

---

### `aigear-env-schema`

Manage the lifecycle of the Pydantic schema file generated from `env.json`.

```
aigear-env-schema {--generate | --delete | --show} [--force]
```

| Argument | Description |
|---|---|
| `--generate` | Generate environment schema file from `env.json` |
| `--delete` | Delete the generated schema file |
| `--show` | Print the current schema file content |
| `--force` | Force regenerate even if the schema already exists (used with `--generate`) |

Generation infers fields from the original project JSON; it preserves legacy bucket fields and does not migrate the configuration. The Python equivalent is `AppConfig.generate_env_schema(forced_generate=True)` for a forced update.

Load a generated model through `AppConfig.raw_as(EnvSchema)` or `EnvConfig.get_config_with_schema(EnvSchema)`. These entry points validate bucket settings before passing data to the project model, supply the default retention period for nested configurations, and preserve old fields for legacy schemas. Directly instantiating a generated class provides only its inferred structural validation. See the [bucket configuration guide](configuration.md#211-storage-bucket-bucket) for defaults and compatibility rules.

Framework maintainers regenerate `common/schema/config_schema.py` from the repository root with `python src/aigear/common/dynamic_type.py`, or call `generate_aigear_config_schema()` from `aigear.common.dynamic_type`. This function generates the structure from `template/env.sample.json`, corrects defaults, optional fields, and bucket constraints, then validates the corrected model against the sample. Optional `env_sample` and `output_path` arguments accept custom paths. The `__main__` block calls this function; the existing `auto_aigear_schema()` generates only the inferred structure and does not apply these corrections. Framework models can be imported directly without runtime subclasses.

---

### `aigear-kms-env`

Encrypt or decrypt `env.json` using Cloud KMS. The default ciphertext path is `kms/<env>/<env>-env.bin` (e.g. `kms/staging/staging-env.bin`).

```
aigear-kms-env {--encrypt | --decrypt}
               [--environment {staging,production}]
               [--input PATH] [--output PATH]
               [--project-id ID] [--location LOC] [--keyring NAME] [--key NAME]
```

| Argument | Default | Description |
|---|---|---|
| `--encrypt` | — | Encrypt `env.json` to a `.bin` ciphertext file. Mutually exclusive with `--decrypt`. |
| `--decrypt` | — | Decrypt a `.bin` ciphertext file to `env.json`. Mutually exclusive with `--encrypt`. |
| `--environment` | `staging` | Target environment (`staging` or `production`). Determines the default ciphertext path. |
| `--input` | `None` | Override the input file path. |
| `--output` | `None` | Override the output file path. |
| `--project-id` | `None` | GCP project ID. Falls back to `env.json` if omitted. |
| `--location` | `None` | KMS location (e.g. `asia-northeast1`). Falls back to `env.json` if omitted. |
| `--keyring` | `None` | KMS keyring name. Falls back to `env.json` if omitted. |
| `--key` | `None` | KMS key name. Falls back to `env.json` if omitted. |

> When decrypting (before `env.json` exists), provide `--project-id`, `--location`, `--keyring`, and `--key` explicitly, since there is no `env.json` to fall back on.

---

### `aigear-logs`

```bash
aigear-logs --version VERSION --run-date YYYY-MM-DD [--time-zone Asia/Tokyo] [--discovery-limit 1000]
aigear-logs --run-id RUN_ID [--version VERSION] [--step STEP_NAME] [--limit 200]
aigear-logs --version VERSION --run-id RUN_ID --format json
aigear-logs --version VERSION --run-id RUN_ID --format full --log-source all
aigear-logs --clear-cache
```

| Option | Behavior |
|---|---|
| `--run-date` | Search by Run start day in the scheduler time zone. Requires a version. Discovery always queries Cloud Logging. |
| `--run-id` | Fetch events across days. Supply a version to disambiguate identities or check the exact V2 record. |
| `--step` | One named step or `all` by default. |
| `--format` | `concise` shows the step timeline, `json` gives structured results and `full` displays individual log entries. |
| `--log-source` | Select `cloud_function`, `ml_pipeline` or `native_deployment`. Omit to merge sources. Use `all` with full output for separate sections. |
| `--limit`, `--discovery-limit` | Per-query limits for details and discovery. Increase a limit after a truncation warning. |
| `--clear-cache` | Remove local detail entries and exit. Incomplete or running results refresh automatically. |

Multiple matches prompt for selection in an interactive shell. In non-interactive mode, select a returned ID with a second command. For automation use `--run-id` with `--format json` and check the returned groups and notes.

The timeline uses confirmed step events and exact commit evidence. VM creation alone leaves the step UNKNOWN. An explicit cancellation yields CANCELLED. A completed deployment step requires a separate service health check. Use [Troubleshooting pipeline logs](troubleshooting-logs.md) for event sources, incomplete timelines and conflicts.
