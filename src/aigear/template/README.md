# Aigear project

Run commands from this directory. Use uv 0.13.6 and Docker Compose with
BuildKit. The images target Linux AMD64 and Python 3.12.

## Dependencies

The root project in `uv_env/` holds shared dependencies. The `pl/` and
`ms/` members add training and serving dependencies. Keep each member's
`aigear-common` dependency. Commit the three TOML files and the lock together.

Without `--dev`, initialization runs `uv lock --project uv_env` whenever
the lock is missing. A stable CLI pins its own version. With a local or
prerelease CLI, uv resolves a published Aigear release and records it in
`uv_env/uv.lock`. If locking fails, the CLI exits with status 1 and preserves
the files for a retry.

Only `--dev` skips automatic locking. It takes no path. New development
projects include an unpinned `"aigear"` dependency and commented examples
under `[tool.uv.sources]`. Existing manifests and locks are preserved.

In developer mode, choose local source, a wheel or a compatible PyPI release in
`uv_env/pyproject.toml` **before** running `uv lock --project uv_env` from
the project root.

Choose one setup before adding business packages.

With `--dev`, the root TOML already contains `[tool.uv.sources]`. Uncomment
only one example for a local source or leave both commented for PyPI.

1. **Local source**. Use `"aigear"` in dependencies. Under `[tool.uv.sources]`,
   set `aigear = { path = "../../../aigear" }`. Adjust the path relative to
   `uv_env/` to point at the checkout containing `pyproject.toml`. Docker
   cannot see an external checkout by default. Use a wheel for the supplied images.
2. **Build a wheel**. Run `uv build --wheel` in the Aigear checkout. Place the
   file in `wheels/` here. Under `[tool.uv.sources]`, set
   `aigear = { path = "../wheels/actual-filename.whl" }` using the real filename.
   Use `"aigear"` or a matching pin. Insert `COPY wheels/ /wheels/` before
   sync in both Dockerfiles and provide the same wheel to remote builds.
3. **PyPI**. Remove the local Aigear source and any wheel copy steps. Pin a
   published version supporting the generated workflow command.

Run `uv lock --project uv_env` and then `uv lock --project uv_env --check`.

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

With the current SDK, `model_service.grpc.port` serves predictions on 50051.
Kubernetes probes use `health_port` 50052 inside the Pod. Compose publishes
only the prediction port. Set `round_robin` to `true` to generate a headless
`-rr` Service for compatible clients. Regenerate the YAML after changes.
Multiprocessing is off by default. The single server uses four threads.
Set `multi_processing.thread_count` to 1 if predictions require serial access.

## Runtime V2 and assets

Each pipeline uses `runtime.training_step` to identify the training boundary.
Automatic recovery defaults to off. Ordinary workflows need no input resolver.
For a versioned external data source, adapt these fields in the pipeline,
keeping the other step settings intact.

```json
{
  "runtime": {
    "training_step": "training",
    "auto_recover": false,
    "input_version": "dataset-v1",
    "input_resolver": "src.pipelines.v1.fetch_data.load.resolve_input"
  },
  "fetch_data": {
    "external_inputs": ["dataset"]
  }
}
```

Replace `v1` with your pipeline name. Implement `resolve_input(version)` to
return a mapping from each declared input name to its immutable version.
Verify the version when reading data and call
`Assets.record_input("dataset", version=actual)`. For reproducible cloud
runs, set `runtime.images` to a map of step names to full image references
with SHA-256 digests. Set a step's `runtime_replay` to `managed_pure` only
when it can be replayed safely using managed I/O.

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
| [Release runbook](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/asset-release-operations.md)
| [Runtime guide](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/pipeline-runtime-operations.md)
