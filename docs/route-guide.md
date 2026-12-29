# Configuration Parameter Guide

## 1. Basic Configuration

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `project_name` | `string` | Project name | `aigear_sklearn_pipeline` |
| `environment` | `string` | Operating environment | `local` |

Configuration is loaded once per process. Set `AIGEAR_ENV_PATH` before starting Aigear to read a different JSON file; otherwise it reads `env.json` in the working directory. Restart the process after changing the file. Generated schemas are written to `config_schema/env_schema.py` in the working directory.

---

## 2. AIGear Configuration (`aigear`)

### 2.1 GCP Configuration (`aigear.gcp`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `gcp_project_id` | `string` | GCP Project ID | `my-project-staging` |
| `location` | `string` | Default GCP resource region | `asia-northeast1` |

#### 2.1.1 Storage Bucket (`bucket`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable GCS bucket creation | `true` |
| `train_bucket.bucket_name` | `string` | Bucket used by pipeline jobs | `test-sklearn-pipeline` |
| `train_bucket.keep_latest` | `integer or null` | Recent training snapshots to keep per version. Omission or null disables automatic retirement | `5` |
| `train_bucket.trash_retention_days` | `integer` | Training trash retention period; defaults to 30 | `30` |
| `release_bucket.bucket_name` | `string` | Bucket used for model releases | `test-sklearn-pipeline-service` |

`trash_retention_days` must be a positive integer. Booleans, strings, floating-point numbers, explicit `null`, zero, and negative values raise a Pydantic `ValidationError`. The `bucket`, `train_bucket`, and `release_bucket` nodes reject unknown fields; `release_bucket` accepts only `bucket_name`. Configuration is still validated when `on` is `false`.

Infrastructure creation, updates, deletion, and status queries read the nested bucket names. Infrastructure create and update synchronize the training bucket trash lifecycle rule using bucket metageneration conditions; status reports whether that rule matches the configured retention period.

**Existing configurations:** When both direct `bucket.bucket_name` and `bucket.bucket_name_for_release` fields exist, the loader assigns them to `train_bucket.bucket_name` and `release_bucket.bucket_name`. These old names take precedence over any nested bucket settings. An incomplete pair is rejected. To migrate, remove both direct names and use the nested structure shown in the [complete example](#4-complete-envjson-example).

The runtime model exposes nested bucket names in both modes. Legacy mode sets `train_bucket.trash_retention_days` to `None` internally and retains existing bucket behavior without enabling trash-directory or lifecycle management. New JSON configuration cannot use `null` for this field. Loading preserves the original JSON and raw configuration cache, so existing project schemas continue to receive their old fields.

Read the runtime configuration through the shared entry point:

```python
from aigear.common.config import AppConfig

bucket = AppConfig.aigear().gcp.bucket
training_name = bucket.train_bucket.bucket_name
release_name = bucket.release_bucket.bucket_name
retention_days = bucket.train_bucket.trash_retention_days
```

`AigearConfig.get_config()` shares this runtime cache. `AppConfig.raw()` and `EnvConfig.get_config_with_json()` expose the original configuration. For project-specific generated models, use `AppConfig.raw_as(EnvSchema)` or `EnvConfig.get_config_with_schema(EnvSchema)` to retain bucket validation and defaults; see [`aigear-env-schema`](cli-reference.md#aigear-env-schema).

**Local storage:** `AssetManagement(..., bucket_on=False)` exposes ordinary files at `asset/buckets/{bucket_name}/{object_path}`; for example, `asset/buckets/train/running/v1/training/model.bin`. JSON files retain their original names and can be opened directly. Generation- and checksum-verified downloads are cached at `asset/cache/{bucket_name}/{pipeline_version}/{generation}/{artifact_path}`. Within a workflow step, stage files for upload with `get_local_path()` under `asset/{pipeline_version}/.staging/{worker}/{data_type}/`. The upload only uses that attempt directory. Paths returned outside a workflow are outside the upload staging directory. Use backend methods for writes to keep versions and checksums consistent. Version and recovery data stay in the private sibling directory `asset/buckets/.aigear-local/`; back it up with the bucket tree after stopping local writers. Existing files in the previous `asset/{bucket_name}/` layout remain in place without automatic import.

`RealGCS` and `LocalGCSMock` have the same constructor and object-operation parameters, defaults, return types, and domain exceptions. Select the backend when creating the client; the calling code for uploads, downloads, JSON, copies, metadata, and lifecycle configuration stays the same. Writes and copies return `ObjectMetadata`; lifecycle reads and updates return `BucketLifecycle`; downloads and deletes return `None`. Generations are opaque decimal strings from the selected store. Local crash recovery restores readable files to the committed version before the next backend operation. Lifecycle eligibility is a shared read-only diagnostic; infrastructure create/update synchronize lifecycle rules separately from asset operations.

#### 2.1.2 Cloud Build (`cloud_build`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable Cloud Build trigger creation | `false` |
| `trigger_name` | `string` | Trigger name | `my-pipeline-trigger` |
| `description` | `string` | Trigger description | `Trigger for sklearn pipeline` |
| `repo_owner` | `string` | Repository owner | `my-org` |
| `repo_name` | `string` | Repository name | `my-repo` |
| `event` | `string` | Trigger event type; `push`, `tag`, and `pull_request` have GitHub repository argument handling. The command builder also has `manual`, `pubsub`, and `webhook` branches, but exposes no event-specific topic/webhook settings. | `push` |
| `branch_pattern` | `string` | Branch name or regex pattern (used when `event` is `push`) | `^main$` |
| `tag_pattern` | `string` | Tag pattern (used when `event` is `tag`) | `^v.*$` |
> The Cloud Build config file path is fixed at `/cloudbuild/cloudbuild.yaml` and cannot be changed. `aigear-init` generates this file automatically.

#### 2.1.3 Cloud KMS (`kms`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable KMS keyring and key creation | `true` |
| `keyring_name` | `string` | KMS keyring name | `my-pipeline-keyring` |
| `key_name` | `string` | KMS encryption key name | `my-pipeline-key` |

> Used to encrypt and decrypt `env.json`. The generated Git hook blocks plaintext in the index and checks the selected environment's ciphertext when `aigear.gcp.kms.on` is enabled.

#### 2.1.4 Pre-built VM Image (`pre_vm_image`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable pre-baked VM image | `false` |

> More creation parameters, use `aigear.infrastructure.gcp.pre_vm_image.PreVMImage`.

#### 2.1.5 Cloud Function (`cloud_function`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable Cloud Function creation | `true` |
| `function_name` | `string` | Function name | `test-sklearn-pipeline-run` |

> Deploys a Gen2 function (Cloud Run service) in Phase 2 of `aigear-infra --create` **without** a Pub/Sub trigger. To connect the function to a topic, also enable `pub_sub` so Phase 3 can create an Eventarc Pub/Sub trigger.

#### 2.1.6 IAM (`iam`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable service account creation | `true` |
| `account_name` | `string` | Service account name | `test-sklearn-pipeline` |

#### 2.1.7 Pub/Sub (`pub_sub`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable Pub/Sub topic creation | `true` |
| `topic_name` | `string` | Topic name | `test-sklearn-pipeline-pubsub` |

> Phase 2 creates the **topic** only. A **subscription** (managed by Eventarc) is created in Phase 3 when **both** `pub_sub.on` and `cloud_function.on` are `true`. Cloud Scheduler and other publishers send messages to the topic; the subscription forwards them to the Cloud Function.

#### 2.1.8 Artifact Registry (`artifacts`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable Artifact Registry creation | `true` |
| `repository_name` | `string` | Repository name | `test-sklearn-pipeline-images` |
| `ms_image_name` | `string` | Model service Docker image name | `my-model-service` |
| `pl_image_name` | `string` | Pipeline Docker image name | `my-pipeline` |
| `image_tag` | `string` | Image tag | `latest` |

#### 2.1.9 Kubernetes (`kubernetes`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable GKE cluster creation | `true` |
| `cluster_name` | `string` | Cluster name | `test-sklearn-pipeline-service-cluster` |
| `num_nodes` | `integer` | Default node count | `1` |
| `min_nodes` | `integer` | Autoscaling minimum | `1` |
| `max_nodes` | `integer` | Autoscaling maximum | `5` |

#### 2.1.9 Logging

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `logging` | `boolean` | Enable verbose GCP logging | `false` |

---

### 2.2 Slack Configuration (`aigear.slack`)

This block is reserved configuration. The current implementation does not read it to send Slack notifications; setting `on: true` does not enable delivery.

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `on` | `boolean` | Enable Slack notifications | `false` |
| `webhook_url` | `string` | Slack incoming webhook URL | `https://hooks.slack.com/...` |

---

## 3. Pipeline Configuration (`pipelines`)

Pipelines are keyed by version name (e.g., `logistic_regression`, `v1`). Each version contains the following top-level fields:

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `venv_pl` | `string` | *(optional)* Venv name for pipeline training steps. Resolves to `/opt/venv/<name>/bin/aigear-task`. Omit to use the image's default `aigear-task`. | `"pl"` |

### 3.1 Scheduler (`scheduler`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `name` | `string` | Cloud Scheduler job name | `test-sklearn-pipeline` |
| `schedule` | `string` | Cron expression — [reference](https://cloud.google.com/scheduler/docs/configuring/cron-job-schedules) | `45 21 * * 0` |
| `time_zone` | `string` | Scheduler time zone (IANA format) — [reference](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) | `Asia/Tokyo` |

### 3.2 Pipeline Steps

Each pipeline step (e.g., `fetch_data`, `preprocessing`, `training`) shares the same structure:

| Field | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `parameters` | `object` | Step-specific input parameters | `{"data_file_name": "breast_cancer.pkl"}` |
| `resources.vm_name` | `string` | Ephemeral VM name for this step | `test-sklearn-fetch-data-vm` |
| `resources.disk_size_gb` | `string` | Boot disk size (GB) | `"50"` |
| `resources.spec` | `string` | Machine type — [reference](https://docs.cloud.google.com/compute/docs/general-purpose-machines#e2-shared-core) | `e2-medium` |
| `resources.gpu` | `boolean` | Whether to attach a GPU | `false` |
| `pipeline_step` | `string` | Python dotted path to the step function | `src.pipelines.logistic_regression.fetch_data.data_from_sklearn.fetch_data` |

### 3.3 Model Service (`model_service`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `release` | `boolean` | Deploy as a gRPC service after training | `true` |
| `venv_ms` | `string` | *(optional)* Venv name for the model service container. Resolves to `/opt/venv/<name>/bin/aigear-task`. Omit to use the image's default `aigear-task`. | `"ms"` |
| `model_class_path` | `string` | Python dotted path to the ModelService class | `src.pipelines.logistic_regression.model_service.logistic_regression_service.ModelService` |
| `resources.vm_name` | `string` | VM name for deploy command | `test-sklearn-model-service-vm` |
| `resources.disk_size_gb` | `string` | Disk size (GB) | `"50"` |
| `resources.spec` | `string` | Machine type — [reference](https://docs.cloud.google.com/compute/docs/general-purpose-machines#e2-shared-core) | `e2-medium` |
| `resources.gpu` | `boolean` | Whether to attach a GPU | `false` |

For Kubernetes YAML generation, `model_class_path` is optional when the image supplies its own startup configuration. If it is omitted (or `model_service` is absent), `aigear-model` writes `grpc_deployment_<environment>.yaml` at the project root and leaves container `command` and `args` unset, using the image's `ENTRYPOINT`/`CMD`. Configure a valid class path to generate the `aigear-task grpc --version VERSION` command automatically.

#### 3.3.1 gRPC Configuration (`model_service.grpc`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `keep_alive.time` | `integer` | Keepalive ping interval (seconds) | `60` |
| `keep_alive.timeout` | `integer` | Keepalive timeout (seconds) | `5` |
| `service_host` | `string` | Listening host | `0.0.0.0` |
| `port` | `string` | Listening port | `50051` |
| `multi_processing.on` | `boolean` | Enable multi-processing | `false` |
| `multi_processing.process_count` | `integer` | Number of processes | `2` |
| `multi_processing.thread_count` | `integer` | Threads per process | `10` |
| `multi_processing.disable_omp` | `boolean` | Disable OpenMP/framework-level thread parallelism | `false` |
| `sentry.on` | `boolean` | Enable Sentry error monitoring | `false` |
| `sentry.dsn` | `string` | Sentry DSN | `https://...@o0.ingest.sentry.io/0` |
| `sentry.traces_sample_rate` | `float` | Sentry trace sample rate | `1.0` |

The values above are examples. If omitted, runtime defaults are `process_count=2`, `thread_count=5`, and `disable_omp=true`. Windows uses a single server process even when `multi_processing.on=true`. `INFERENCE_NUM_THREADS` sets the thread cap used when `disable_omp` is enabled; its default is `1`.

> **`disable_omp`**: When enabled, Aigear sets ML/BLAS thread environment variables before loading the model, then applies thread limits to already imported PyTorch and TensorFlow modules. The limit is `INFERENCE_NUM_THREADS` (default `1`), independent of gRPC's `thread_count`. Disabling this option skips these settings; it does not restore limits set earlier in the process.

---

## 4. Complete `env.json` Example

```json
{
    "project_name": "aigear_sklearn_pipeline",
    "environment": "staging",
    "aigear": {
        "gcp": {
            "gcp_project_id": "",
            "location": "asia-northeast1",
            "bucket": {
                "on": true,
                "train_bucket": {
                    "bucket_name": "test-sklearn-pipeline",
                    "keep_latest": 5,
                    "trash_retention_days": 30
                },
                "release_bucket": {
                    "bucket_name": "test-sklearn-pipeline-service"
                }
            },
            "cloud_build": {
                "on": false,
                "trigger_name": "",
                "description": "",
                "repo_owner": "***",
                "repo_name": "",
                "event": "push",
                "branch_pattern": "",
                "tag_pattern": ""
            },
            "kms": {
                "on": true,
                "keyring_name": "my-pipeline-keyring",
                "key_name": "my-pipeline-key"
            },
            "pre_vm_image": {
                "on": false
            },
            "cloud_function": {
                "on": true,
                "function_name": "test-sklearn-pipeline-run"
            },
            "iam": {
                "on": true,
                "account_name": "test-sklearn-pipeline"
            },
            "pub_sub": {
                "on": true,
                "topic_name": "test-sklearn-pipeline-pubsub"
            },
            "artifacts": {
                "on": true,
                "repository_name": "test-sklearn-pipeline-images",
                "ms_image_name": "test-sklearn-model-service",
                "pl_image_name": "test-sklearn",
                "image_tag": "latest"
            },
            "kubernetes": {
                "on": true,
                "cluster_name": "test-sklearn-pipeline-service-cluster",
                "num_nodes": 1,
                "min_nodes": 1,
                "max_nodes": 5
            },
            "logging": false
        },
        "slack": {
            "on": false,
            "webhook_url": ""
        }
    },
    "pipelines": {
        "logistic_regression": {
            "venv_pl": "pl",
            "scheduler": {
                "name": "test-sklearn-pipeline",
                "schedule": "45 21 * * 0",
                "time_zone": "Asia/Tokyo"
            },
            "fetch_data": {
                "parameters": {
                    "data_file_name": "breast_cancer.pkl"
                },
                "resources": {
                    "vm_name": "test-sklearn-fetch-data-vm",
                    "disk_size_gb": "50",
                    "spec": "e2-medium",
                    "gpu": false
                },
                "pipeline_step": "src.pipelines.logistic_regression.fetch_data.data_from_sklearn.fetch_data"
            },
            "preprocessing": {
                "parameters": {
                    "feature_file_name": "features_data.pkl",
                    "scaler_model": "scaler_model.pkl"
                },
                "resources": {
                    "vm_name": "test-sklearn-preprocessing-vm",
                    "disk_size_gb": "50",
                    "spec": "e2-medium",
                    "gpu": false
                },
                "pipeline_step": "src.pipelines.logistic_regression.preprocessing.feature_processing.feature_processing"
            },
            "training": {
                "parameters": {
                    "logistic_model": "logistic_regression.pkl"
                },
                "resources": {
                    "vm_name": "test-sklearn-training-vm",
                    "disk_size_gb": "50",
                    "spec": "e2-medium",
                    "gpu": false
                },
                "pipeline_step": "src.pipelines.logistic_regression.training.train.train_model"
            },
            "model_service": {
                "release": true,
                "venv_ms": "ms",
                "grpc": {
                    "keep_alive": {
                        "time": 60,
                        "timeout": 5
                    },
                    "service_host": "0.0.0.0",
                    "port": "50051",
                    "multi_processing": {
                        "on": false,
                        "process_count": 3,
                        "thread_count": 1,
                        "disable_omp": true
                    },
                    "sentry": {
                        "on": false,
                        "dsn": "",
                        "traces_sample_rate": 1.0
                    }
                },
                "resources": {
                    "vm_name": "test-sklearn-model-service-vm",
                    "disk_size_gb": "50",
                    "spec": "e2-medium",
                    "gpu": false
                },
                "model_class_path": "src.pipelines.logistic_regression.model_service.logistic_regression_service.ModelService"
            }
        }
    }
}
```

---

## 5. CLI Command Reference

Commands that load configuration use `AIGEAR_ENV_PATH` when set, otherwise `env.json` from the current working directory. `aigear-init` scaffolds files without loading configuration. KMS `--input` and `--output` control encryption/decryption file paths independently; their defaults still use the working directory.

| Command | Arguments | Description |
| :--- | :--- | :--- |
| `aigear-init` | `--name`, `--pipeline_versions` | Scaffold a new project |
| `aigear-infra` | `--create`, `--update`, `--delete`, `--status` | Provision, update, tear down, or query all infrastructure defined in `env.json` |
| `aigear-env-schema` | `--generate`, `--delete`, `--show`, `--force` | Manage the lifecycle of the Pydantic schema generated from `env.json` |
| `aigear-kms-env` | `--encrypt`, `--decrypt`, `--environment`, `--input`, `--output`, `--project-id`, `--location`, `--keyring`, `--key` | Encrypt or decrypt `env.json` using Cloud KMS |
| `aigear-image` | `--create`, `--delete`, `--clear`, `--retag`, `--push`, `--all`, `--dockerfile_path`, `--build_context`, `--is_service`, `--src_tag`, `--target_tag` | Build, delete, clear, or re-tag Docker images; optionally sync to Artifact Registry |
| `aigear-scheduler` | `--create`, `--update`, `--delete`, `--status`, `--list`, `--run`, `--pause`, `--resume`, `--version`, `--step_names`, `--env` | Manage Cloud Scheduler jobs for pipeline steps; `--env` selects staging or production deployment YAML |
| `aigear-task workflow` | `--version`, `--step` | Run a single pipeline step locally (step name looked up from `env.json`) |
| `aigear-task grpc` | `--version` | Start a gRPC model serving server (model class path read from `env.json`) |
| `aigear-model` | `--version`, `--local`/`--staging`/`--production`, `--yaml`/`--deploy`/`--update`/`--delete`/`--status`, `--service_ports`, `--replicas`, `--port` | Generate YAML and manage the full lifecycle of a gRPC model service (local Kubernetes or GCP) |
| `aigear-logs` | `--version`, `--run-date`, `--run-id`, `--step`, `--format`, `--log-source`, `--time-zone`, `--limit`, `--discovery-limit`, `--clear-cache` | Discover runs and query step timelines or raw logs; see the [CLI reference](cli-reference.md#aigear-logs) |

---

## 6. Usage Instructions

> [!TIP]
> Follow these steps to get started quickly:

1. Save the configuration as `env.json` in the project **root directory**.
2. Fill in `gcp_project_id` and other environment-specific values.
3. Set `on: true` only for services you intend to use — unused services should remain `false`.
4. Run `aigear-infra --create` to provision infrastructure (requires GCP owner-level permissions; recommended to run in Cloud Shell).
5. Run pipeline steps with `aigear-task workflow --version <version> --step <step_name>`.

Workflow commands acquire managed execution ownership. Newly created or updated scheduler jobs carry the training bucket identity, enabling the same protocol across Cloud Function and VM steps; update existing jobs to adopt it. The protocol reserves `running/{pipeline_version}/manifest.json` with conditional writes, keeps ownership while waiting for the next VM, and rejects replayed runs and obsolete step attempts. A process must claim its attempt before it can install a writable context; copying run identifiers into environment variables does not create one.

Internal integrations must commit a step before dispatching its successor, and persist `finalizing` before invoking an idempotent checkpoint-sealing callback. A failed seal or terminal write retains ownership for retry. Recovery requires confirmation that the original execution has stopped, reconciliation of pending writes, and a fresh attempt token; elapsed time does not grant takeover. Snapshot registration is explicit; runs without a call to `Assets.register_snapshot()` do not create snapshots.

Each local `aigear-task workflow` command creates a distinct run. A later command can reuse valid feature files produced by an earlier run; their production identity remains unchanged. Rewriting an upstream step marks dependent results stale before the first object is changed. Unrelated results remain valid. Cloud scheduler steps share one run across VM handoffs.

Use `AssetManagement.upload()` and `copy_blob()` inside a workflow step. Writes outside the executor raise an error directing callers to the workflow entry point. `download()` reads a committed, valid production record and records managed lineage when called inside a workflow. External downloads reserve a shared reader token in the workspace manifest before checking lineage and release it after the download or cache read. While any token is held, local and cloud runs for that version and workspace restoration are blocked. A step inside the owning run uses its existing worker ownership to read committed upstream artifacts. If a reader process dies, internal recovery may remove its exact token through `RunOwnership.recover_stopped_reader(token, confirm_stopped=...)` after confirming that reader has stopped. Reader tokens do not expire. Pending uploads are not visible as valid artifacts. Successful reruns remove outputs the step no longer produces; a previously productive step that returns no output fails rather than silently reusing its historical files. A zero-output management step is committed and deduplicated separately.

A failed step cleans only the output generations it owns. Conflicting external writes and interrupted cleanup retain pending state and ownership for explicit recovery. URI credentials, query parameters, and fragments supplied through the internal input recorder are removed before persistence. Use `Assets.record_input(name, uri=..., version=...)` inside an artifact-producing workflow step to record external inputs. Do not pass credentials in labels or versions.

Use the public facade for snapshots:

```python
from aigear import Assets

assets = Assets("v1")  # Binds configuration; no bucket IO or run is created.
checkpoint = assets.register_snapshot()
checkpoints = assets.list()
checkpoint = assets.get(checkpoint.run_id)
```

Run all configured workflow steps under one local run with `aigear-task workflow --version <version>`. A command with `--step` executes a single step.

Call `register_snapshot()` after the final training upload or after training commits. All requested predecessors must have committed. Registration verifies the files and their lineage, freezes training inputs and outputs, and creates a sealed snapshot. Identical retries return the same snapshot. Registering leaves the running files in place.

At step startup, the worker invalidates its previous outputs and affected downstream records, then conditionally deletes its own previous managed objects before it executes user code. It commits new outputs only after the step succeeds.

`list()` and `get(run_id)` return `SnapshotInfo` and do not repair operations. `list(include_trash=True)` also includes retired snapshots when available. Query results expose only committed members and report pending operation status; their integrity status is unverified until object validation is performed by an operation. Unknown run IDs raise `SnapshotNotFound`. For local storage without configuration, bind explicitly with `Assets("v1", bucket_name="train", bucket_on=False)`.

### Keeping recent training snapshots

Existing projects can omit `train_bucket.keep_latest` or set it to `null` to leave automatic retirement disabled. The new project template suggests 5. Use a positive integer. A successful training run with a committed, sealed snapshot moves older snapshots of the same pipeline version into trash. A first registration after success also applies the policy. Failed runs, unregistered outputs, local mock storage and legacy bucket settings skip automatic retirement. The release bucket is unchanged.

```python
# During a workflow step
assets.set_keep_latest(10)  # Applies across subsequent steps in this run
preview = assets.retire(dry_run=True)
assets.set_keep_latest(None)  # Restore the configured count

# Explicit maintenance, independent of the automatic policy
preview = assets.retire(keep_latest=3, dry_run=True)
```

An explicit count overrides the run setting for one call. Outside a workflow, `set_keep_latest` applies to that handle only. An omitted count uses the override or configuration and returns a skipped result if neither exists. Passing `None` directly to `retire` remains invalid. A manual call with `dry_run=False` acts immediately.

Selection uses descending seal time, falling back to registration time, then descending run ID. Active, unsealed and referenced snapshots stay protected and can increase the retained total. A preview reports pending operations and workspace conflicts without modifying storage.

For managed GCE workflows, update the Cloud Function and all worker images together before enabling this field. The final VM probes the workspace after publishing the terminal callback. When enabled, the final image needs the updated SDK, matching training bucket configuration and storage permissions. The helper checks the attempt and waits up to 30 polling intervals of two seconds for success. A timeout or a maintenance error leaves the training result intact. Check `asset_auto_retire_failed` or `asset_retention_probe_failed` and preview `assets.retire(dry_run=True)` before retrying.

Retirement copies and verifies the complete destination before deleting fixed source generations, removing the source manifest last. A retry first reconciles a pending migration and then recalculates retention. Both sides of an interrupted move represent one logical snapshot; queries do not repair it. `OperationIncomplete` carries the operation ID, phase, cause and partial `RetirementResult`, including earlier groups that already completed.

After source cleanup, all trash members and the final manifest receive the same fixed UTC `retired_at` as Custom-Time. Metadata retries reuse that time, so an old model entering trash today starts its retention period today. Retirement never changes bucket lifecycle rules or starts a background cleanup service. Legacy bucket configuration with retention disabled skips trash queries and rejects retirement until migrated to the nested configuration with a positive retention period.

Restore a precise retired run with `assets.restore(run_id, target="assets")` or `assets.restore(run_id, target="running")`. Both return `RestoreResult`; repeat a failed operation with the same run ID and target. A different target is rejected while recovery is pending. Source corruption or conflicting destination versions stop the operation. Restoring to assets keeps the original registration time, producer identities and sealed state, so a later retire still sorts by that original time. A complete identical assets destination can be adopted and its remaining trash source cleaned safely.

Restoring to running requires an idle workspace, including the interval between cloud VMs. The operation blocks training and managed reads while it replaces the complete manifest-selected file set. It conditionally removes only previously managed files that are absent from the snapshot; untracked files remain outside the committed artifact set. Producer identities and recorded historical inputs remain intact, while restored object generations and the workspace revision change. Downloads therefore use newly verified generation-specific cache entries. `last_run_id` is cleared and the replay watermark is retained. Once a newer run modifies the workspace, retrying an older completed restore is rejected.

Restored objects do not inherit trash Custom-Time. Both targets use destination-commit-before-source-cleanup, and an interrupted restore retains its fixed source, target and progress for retry. Existing snapshot queries remain read-only.

Publish a sealed snapshot explicitly. Local mode skips delivery.

```python
from aigear import AssetManager

with AssetManager.from_config("v1") as assets:
    published = assets.publish_model(asset_id=checkpoint.asset_id, extra_files=["features/scaler_model.pkl"])
```

Use `assets.rollback_release()` to restore the previous release when needed.

The default release path is the pipeline version. With `files=[...]`, only the listed snapshot paths are published. By default, publication places all valid `training/` files and explicitly selected extra files at the root of the release path, using each file's basename. For example, `training/model.pkl` and `features/scaler_model.pkl` become `v1/model.pkl` and `v1/scaler_model.pkl`. Existing releases and backups retain the paths recorded in their manifests, so consumers may encounter the previous layout after a rollback. Extra entries must be distinct committed files; directories, URLs, wildcards, unknown files and mapped-name collisions are rejected before writes.

Publication holds workspace and release-manifest ownership in that order. It first copies and verifies the entire previous release, including extra files, into the single `backup/{release_path}` group. Only a committed complete backup can be rolled back. The candidate replaces the live files and removes obsolete managed members before committing the release manifest. Repeating an identical file set, content and provenance does not rotate the backup. Changes to extra files count as a new release. Publication does not register an assets checkpoint.

`rollback()` restores the complete backup and leaves it in place; it does not exchange current and backup. Use the same custom path as publication. Missing current members are written with create-only conditions, and conflicting external versions are rejected. If publication fails after a complete backup was committed, rollback can recover that backup without finishing the candidate. A first publication with no backup reports `BackupUnavailable` and retains its pending state for an identical publication retry.

`OperationIncomplete` reports the fixed operation ID, phase, cause and partial `ReleaseInfo`. Retry with the same path and extra selection after the executing call stops. An active executor blocks both a retry and rollback. After a process crash, internal recovery can release the exact reservation via `ReleaseManager.recover_stopped_executor(operation_id, executor_token, confirm_stopped=...)` after confirming that executor stopped. Source and target versions stay fixed. A recovered operation also converges a stopped run already in `finalizing`, preserving its original succeeded/failed outcome. Pending workspace operations prevent a step from committing successfully. Bucket lifecycle rules are not changed by publishing or rollback.

Consumers load the release bucket with `read_release(bucket, release_path, max_attempts=3)` from `aigear.management.release`. It returns a `ReleaseBundle` containing the fixed manifest generation and an immutable mapping of all published member bytes. The helper reads a committed manifest, downloads every member at its recorded generation, checks size/CRC32C, then confirms the manifest again. Pending groups, missing files, checksum failures and concurrent publication receive only bounded retries; no unversioned download or old cached scaler is substituted. Unsupported manifest schemas and permission errors are rejected.

Bind a remote consumer to `AppConfig.aigear().gcp.bucket.release_bucket.bucket_name` with `RealGCS(project_id, release_bucket_name)`. Decode the entire candidate before replacing one current-group reference:

```python
import pickle
from aigear.management.release import read_release

class Models:
    def __init__(self, release_bucket):
        self.bucket = release_bucket
        self.current = None

    def reload(self):
        bundle = read_release(self.bucket, "models/current")
        candidate = (
            pickle.loads(bundle.files["model.pkl"]),
            pickle.loads(bundle.files["scaler.pkl"]),
        )
        self.current = candidate
```

A read or decoder failure leaves the previous `current` group intact; a new instance remains unready while `current` is `None`. Capture `group = models.current` once per request so model and scaler are taken from the same group even during reload. The helper also accepts `LocalGCSMock` for local consumers and tests.

The trash period is a minimum age for explicit purge. Preview `assets.purge_trash(older_than_days=30, dry_run=True)` and review the candidates before executing with `dry_run=False`. Automatic retirement never purges objects. Infrastructure checks for conflicting lifecycle rules. A legacy managed Delete rule requires review and removal before retirement or purge. Legacy settings with trash disabled skip these checks.

Existing projects can migrate configuration to nested `train_bucket` and `release_bucket` fields, set a positive `trash_retention_days`, and regenerate their environment schema with `aigear-env-schema --generate --force`. Update scheduler jobs and the Cloud Function together before starting managed cloud workflows. Infrastructure lifecycle synchronization is a separate explicit `aigear-infra --update` action. Back up existing configuration and bucket data before migration.

Legacy objects under `{version}/{category}/...` and old local files are not automatically imported, registered, moved or deleted. Regenerate them through workflow producer steps, or explicitly upload selected legacy content from a workflow step with `AssetManagement`, then register after that step commits. This establishes producer identity and current lineage; copying a legacy directory into `running/` does not establish managed records. Checkpoint creation and publication remain explicit calls.

For interruption recovery, inspect `OperationIncomplete` and the read-only snapshot results first. Confirm that the original worker has stopped before resuming execution ownership; do not delete manifests or rotate ownership tokens manually. Repeat the same operation with its original run ID, restore target, release path and extra-file selection. Fixed generations prevent a retry from overwriting external changes. An integrity or version conflict requires investigation of the reported objects rather than an unconditional copy. Resume pending work before starting another producer or management operation.

Framework validation runs `python -m pytest tests/ -q` on Python 3.12 with Node 24 and Bash available. It includes actual Node protocol execution and shared local/GCS-SDK contract scenarios; the SDK transport in these default tests is simulated. Real GCS validation is opt-in: set `AIGEAR_TEST_GCS_BUCKET` to an explicitly authorized test bucket, optionally set `AIGEAR_TEST_GCS_PROJECT`, configure ADC, and run `python -m pytest tests/db/test_live_gcs_assets.py -q`. This test creates only small uniquely named objects under `aigear-contract-test/`, checks conditional versions, copies and Custom-Time, and conditionally cleans its own objects. It does not update lifecycle rules. Without a configured bucket, directory discovery excludes the live GCS test. Real GCS, VM handoffs and deployed lifecycle execution remain unverified. The Docker integration test also requires explicit opt-in. Set `AIGEAR_TEST_WHEEL` to a freshly built wheel path to include it in the suite.

---

## 7. Security Best Practices

> [!WARNING]
> Observe the following conventions to keep the project secure:

- **`env.json` encryption** — The generated hook rejects an indexed `env.json`. With KMS enabled, it checks the ciphertext for the top-level `environment` against the local configuration's modification time. For staging, run `aigear-kms-env --encrypt --environment staging` and stage `kms/staging/staging-env.bin`. On a new machine, run `aigear-kms-env --decrypt --environment staging --project-id ID --location LOC --keyring NAME --key NAME`.
- **Permission separation**: Infrastructure creation (`aigear-infra`) requires owner-level GCP permissions and should be run in Cloud Shell. Day-to-day pipeline commands require only developer-level permissions.
- **Environment isolation**: Keep separate `env.json` files for production and staging; never share them across environments.
- **Restart after changes**: After modifying `env.json`, restart the application or container to load the updated configuration.
