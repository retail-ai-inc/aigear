# Configuration Parameter Guide

See the [architecture guide](architecture.md) for how the runtime uses these
settings, or start with the [complete tutorial configuration](#4-complete-envjson-example).

## 1. Basic Configuration

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `project_name` | `string` | Project name | `aigear_sklearn_pipeline` |
| `environment` | `string` | Top-level environment used for KMS and build configuration. Select local storage with `bucket.on`. | `staging` |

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
| `on` | `boolean` | Use GCS and manage configured buckets. Set to `false` for local assets. | `true` |
| `train_bucket.bucket_name` | `string` | Bucket used by pipeline jobs | `test-sklearn-pipeline` |
| `train_bucket.keep_latest` | `integer or null` | Positive count of recent training snapshots to keep per version. Omission or null disables automatic retirement. | `5` |
| `train_bucket.trash_retention_days` | `integer` | Minimum trash retention in days. Defaults to 30. | `30` |
| `release_bucket.bucket_name` | `string` | Bucket used for model releases | `test-sklearn-pipeline-service` |

`trash_retention_days` must be a positive integer. Booleans, strings, floating-point numbers, explicit `null`, zero, and negative values raise a Pydantic `ValidationError`. The `bucket`, `train_bucket`, and `release_bucket` nodes reject unknown fields; `release_bucket` accepts only `bucket_name`. Configuration is still validated when `on` is `false`.

The configured period sets the minimum age for [explicit trash purge](asset-management.md#purge-trash).
Infrastructure creation and updates check for [conflicting lifecycle rules](asset-management.md#check-bucket-lifecycle-rules).
Retirement leaves data in trash until a purge succeeds.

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

See [storage backends](asset-management.md#storage-backends) for local mounts and
bucket layout, [retention and cleanup](asset-management.md#retention-and-cleanup)
for snapshot policies, and [migration](asset-management.md#migration-from-legacy-versions)
before reusing an older workspace.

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

The scaffold writes `cloudbuild/cloudbuild.yaml`. The build decrypts `kms/<environment>/<environment>-env.bin` before both image builds. The trigger uses the top-level `environment` for `_ENVIRONMENT`. Ensure the build can access the key and ciphertext even if `kms.on` is false because you manage the key separately.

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
| `on` | `boolean` | Provision custom training VM images | `false` |

The default worker image names are `ml-training-cpu-image` and `ml-training-gpu-image`. Disabling provisioning assumes the required images are available.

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

#### 2.1.10 Logging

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

### Optional runtime settings

Place `runtime` under one pipeline version, alongside `scheduler`. Normal runs can omit the entire object. The framework recognizes these five keys.

| Field | When to use it |
| --- | --- |
| `training_step` | Defaults to `training`. Specify another step name if it produces the final model. Snapshot registration checks the committed prefix through that step and the corresponding outputs. This setting does not reorder steps. |
| `auto_recover` | Defaults to `false`. Allows an external caller to run `aigear-task inspect --apply` once. It creates no background process. See [recovery decisions](troubleshooting-logs.md#recover-an-interrupted-run). |
| `input_version` | Immutable input identifier for scheduled runs. Pair with the resolver for versioned external sources. |
| `input_resolver` | Dotted Python function path. The function takes a version and returns a mapping from declared source names to immutable identifiers. Use the actual pipeline module name. |
| `images` | Map step names to image references. For a resumable cloud plan, pin every requested image with `@sha256:…` and set an immutable input version. |

For a resumable local run, provide `AIGEAR_RUNTIME_REVISION` (40 or 64 lowercase hexadecimal characters) and an immutable `AIGEAR_INPUT_VERSION` in the worker environment. Changing the plan can invalidate an existing business key. Recurring jobs reject a constant `scheduler.idempotency_key`.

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
| `external_inputs` | `array of strings` | Optional names of external sources to verify when resuming a run. See [advanced external input tracking](asset-management.md#advanced-external-input-tracking). | `["breast_cancer"]` |
| `runtime_replay` | `string` | Opt in only for a local step that is safe to repeat and uses managed I/O exclusively. | `managed_pure` |

### 3.3 Model Service (`model_service`)

| Parameter | Type | Description | Example |
| :--- | :--- | :--- | :--- |
| `release` | `boolean` | Include the requested `model_service` step in a scheduler queue. Training code publishes the model separately. | `true` |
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
| `health_port` | `integer or numeric string` | Optional dedicated gRPC Health listener, distinct from the prediction port. Otherwise probes share the prediction port. | `50052` |
| `round_robin` | `boolean` | Generate a second, headless `-rr` Service for clients that discover Ready Pod addresses. Defaults to `false`. | `true` |
| `service_type` | `string` | Primary Service type, `LoadBalancer` by default or `ClusterIP` for internal traffic. | `ClusterIP` |
| `startup_probe_module` | `string` | Optional dotted Python module for a non-local startup exec probe. The module must exit successfully. Readiness still uses gRPC Health. | `app.check_model` |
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

Save this configuration as `env.json` for the [scikit-learn tutorial](tutorial.md).
It uses local storage and the four tutorial modules. For a scheduled cloud
run, follow the [staging setup](tutorial.md#6-schedule-a-staging-run-on-gcp)
to enable GCS, configure resource names and check VM images.

| Setting | Fresh `aigear-init` project | Scikit-learn tutorial |
| --- | --- | --- |
| Storage | GCS enabled | Local `asset/` directory |
| Health / prediction | Both on 50051 | Health on 50052, prediction on 50051 |
| Service discovery | Primary Service only | Primary and headless `-rr` Services |
| Worker settings | Multiprocessing off, one thread | Four processes with four threads each on Linux |
| Prebuilt VM image provisioning | Enabled | Disabled |

```json
{
    "project_name": "aigear_sklearn_pipeline",
    "environment": "staging",
    "aigear": {
        "gcp": {
            "gcp_project_id": "",
            "location": "asia-northeast1",
            "bucket": {
                "on": false,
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
                "trigger_name": "test-sklearn-pipeline",
                "description": "",
                "repo_owner": "your-github-org",
                "repo_name": "your-repo-name",
                "event": "push",
                "branch_pattern": "test-sklearn-pipeline",
                "tag_pattern": ""
            },
            "kms": {
                "on": false,
                "keyring_name": "test-sklearn-pipeline-keyring",
                "key_name": "test-sklearn-pipeline-key"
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
                    "health_port": 50052,
                    "round_robin": true,
                    "multi_processing": {
                        "on": true,
                        "process_count": 4,
                        "thread_count": 4,
                        "disable_omp": true
                    },
                    "sentry": {
                        "on": false,
                        "dsn": "",
                        "traces_sample_rate": 1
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

## 5. Apply configuration changes

Save `env.json` in the project root and restart processes that use it. The
[CLI reference](cli-reference.md) lists commands and options. The
[KMS command](cli-reference.md#aigear-kms-env) has separate `--input` and
`--output` options for encryption and decryption.

| Change | What to do next |
| --- | --- |
| Add or rename configuration fields | Regenerate the [typed schema](cli-reference.md#aigear-env-schema) if your code imports it. |
| Change the step order, bucket names or image references | [Update the Scheduler job](cli-reference.md#aigear-scheduler) and verify its stored task list. |
| Change a gRPC port, probe or Service setting | [Regenerate the manifest](cli-reference.md#aigear-model), review custom changes and rebuild the service image before scheduled deployment. |
| Upgrade an existing Cloud Function | Follow the [source redeployment steps](troubleshooting-logs.md#redeploy-existing-cloud-function-source). |
| Change the input version or code revision | Use a new idempotency key for the new plan. [Inspect an interrupted run](troubleshooting-logs.md#recover-an-interrupted-run) before starting another. |

### Estimate cloud resource usage

Estimate usage for your own region and workload before running
`aigear-infra --create`. Cloud resources can continue to incur charges
between training runs.

- **Workflow VMs**. Multiply expected runs by each step's VM lifetime.
  Account for its machine type, disk size and GPU settings. The
  `model_service.resources` block sizes the temporary deployment VM.
- **Serving**. Estimate node hours from the GKE node pool and scaling limits.
  Check Pod requests, replica counts and the Service type in the manifest.
- **Storage**. Include working files, snapshots, trash, release backups and
  container images. Retired files continue to occupy storage until purged.
- **Other services**. Include builds, scheduling, messaging, logging, network
  traffic and key usage when applicable.

## 6. Security Best Practices

- **`env.json` encryption** — The generated hook rejects an indexed `env.json`. With KMS enabled, it checks the ciphertext for the top-level `environment` against the local configuration's modification time. For staging, run `aigear-kms-env --encrypt --environment staging` and stage `kms/staging/staging-env.bin`. On a new machine, run `aigear-kms-env --decrypt --environment staging --project-id ID --location LOC --keyring NAME --key NAME`.
- **Permission separation** — Give the provisioning identity the resource and IAM permissions needed for the enabled infrastructure. Use separate, appropriately scoped identities for training, publishing and deployment.
- **Environment isolation** — Keep separate `env.json` files for production and staging.
- **Debugging** — Redact credentials, signed URLs and private identifiers before sharing logs or configuration in a public issue.
