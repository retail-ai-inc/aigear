# Aigear project

Run commands from this directory. Use uv 0.13.6 and Docker Compose with
BuildKit. The images target Linux AMD64 and Python 3.12.

## Dependencies

The root project in `uv_env/` holds shared dependencies. The `pl/` and
`ms/` members add training and serving dependencies. Keep each member's
`aigear-common` dependency. Commit the three TOML files and the lock together.

A stable `aigear-init` pins the installed `aigear` version and generates
`uv_env/uv.lock` for a new project. Both images use the same lock. After
editing the manifests manually, run `uv lock --project uv_env`.

If you initialized with `--dev` to test an unpublished build, configure
the source before locking. See the [dependency guide](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/dependency-management.md#choose-an-aigear-source).

Choose only the packages you need. For example:

```sh
uv add --project uv_env numpy scikit-learn --no-sync
uv add --project uv_env --package aigear-pl optuna --no-sync
uv add --project uv_env --package aigear-ms fastapi --no-sync
uv lock --project uv_env --check
```

## Configure the project

Copy `env.sample.json` to `env.json`. Each requested version has its own
configuration. Both Compose files select the first version. To use another,
change the `--version` value in both files. Check the storage settings before
running. For local workflow storage set `aigear.gcp.bucket.on` to `false`.

Implement the following entry points under `src/pipelines/<version>/`, or
change the corresponding import paths in `env.json`.

| File | Entry point |
| --- | --- |
| `fetch_data/load.py` | `fetch_data(pipeline_version)` |
| `preprocessing/feature_processing.py` | `feature_processing(pipeline_version)` |
| `training/train.py` | `train_model(pipeline_version)` |
| `model_service/service.py` | `ModelService` with `predict(self, data)` |

Keep `venv_pl` and `model_service.venv_ms` aligned with the Dockerfiles and
Compose command paths. If your code imports `config_schema.env_schema`, run
`aigear-env-schema --generate` after preparing `env.json`. Regenerate with
`--force` after changing the configuration structure.

The Git hook rejects an indexed `env.json`, even when KMS is disabled.
With `aigear.gcp.kms.on` enabled it also checks the ciphertext for the
top-level `environment`. For example, for staging run
`aigear-kms-env --encrypt --environment staging` and stage
`kms/staging/staging-env.bin`. The supplied Cloud Build workflow always
decrypts that environment's file, even if you manage KMS keys separately.

## Build and run

The images install locked dependencies into `/opt/venv/pl` and
`/opt/venv/ms`. Rebuild both when shared versions change. Each service
mounts this project directory so local training and serving share the same
`asset/` tree, including hidden metadata.

Run the three training steps as one workflow. Start serving after it exits
successfully. The gRPC service listens on port 50051.

```sh
docker compose -f docker-compose-pl.yml build
docker compose -f docker-compose-ms.yml build
docker compose -f docker-compose-pl.yml run --rm pipeline_training
docker compose -f docker-compose-ms.yml up
```

## Local Kubernetes and gRPC

Compose uses project-scoped local images by default. For Docker Desktop
Kubernetes, set a nonempty `aigear.gcp.gcp_project_id` and configure
`aigear.gcp.artifacts` in `env.json`. Replace `VERSION` with the pipeline name.

```sh
aigear-model --version VERSION --local --yaml
aigear-image --create --all
```

These commands generate the manifest and build matching local tags without
pushing. Alternatively, set `AIGEAR_MS_IMAGE` to the exact container image
in `grpc_deployment_local.yaml` before running the Compose build. Use
`AIGEAR_PL_IMAGE` to override the training tag. The local manifest uses
`imagePullPolicy: Never`, so the matching image must be available locally.

The sample uses port 50051 for predictions and gRPC Health. It disables
multiprocessing and sets `multi_processing.thread_count` to 1. To isolate
health probes, set `model_service.grpc.health_port` to a separate port
such as 50052. Compose publishes only the prediction port. Set `round_robin`
to `true` to generate a headless `-rr` Service for compatible clients.
Regenerate the YAML after changes.

## Runtime V2 and assets

Ordinary workflows can omit `runtime`. The training step defaults to
`training` and automatic recovery is disabled by default.
Within a workflow step, `download()` automatically records which managed
files the step read. For external datasets that must stay fixed across
restarts, see [advanced external input tracking](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/asset-management.md#advanced-external-input-tracking).

When using managed assets, call `assets.register_snapshot()` after the last
training upload. Include any required preprocessing files when publishing.
Load the model and its matching preprocessing files together with
`assets.read_release_files()`. For GCS training, the sample retains five
snapshots and sets a 30-day trash retention period. Omit `keep_latest` or
set it to `null` to disable automatic count-based retention.

To preview a release, replace `VERSION` and `RUN_ID` and adjust or omit the
scaler path. Repeat `--extra-file` for additional files.

```sh
aigear-assets register-to-release-gcs --version VERSION --asset-id RUN_ID \
    --extra-file features/scaler_model.pkl --dry-run --json
```

Confirm the plan includes every serving file. In local mode the command
returns `skipped` and leaves training files untouched.

[Dependency guide](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/dependency-management.md)
| [Tutorial](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/tutorial.md)
| [Asset management](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/asset-management.md)
| [Run recovery](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/troubleshooting-logs.md#recover-an-interrupted-run)
