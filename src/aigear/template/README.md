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
`uv_env/uv.lock`. For release 0.2.1 the generated training command specifies
each step explicitly. If locking fails, the CLI exits with status 1 and
preserves the files for a retry.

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

## Build and run

```sh
docker compose -f docker-compose-pl.yml build
docker compose -f docker-compose-ms.yml build
```

The images install locked dependencies into `/opt/venv/pl` and
`/opt/venv/ms`. Rebuild both when shared versions change and check that
the service can load a model produced by training.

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
Compose command paths. Keep plaintext configuration out of Git. Use `kms/`
for encrypted configuration.

Run the three training steps as one workflow. Start serving after it exits
successfully. The gRPC service listens on port 50051.

```sh
docker compose -f docker-compose-pl.yml run --rm pipeline_training
docker compose -f docker-compose-ms.yml up
```

[Dependency guide](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/dependency-management.md)
| [Tutorial](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/tutorial.md)
| [Release runbook](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/asset-release-operations.md)

With a release-capable SDK, preview a completed run using
`aigear-assets publish --version VERSION --snapshot-id RUN_ID --dry-run --json`.
Add each required preprocessing file with `--extra-file`. Confirm the plan
contains the entire serving group before publishing. In local mode this
command returns `skipped` and leaves your training files untouched.
