# Managing training and serving dependencies

A project has one uv workspace and two runtime environments. Run the commands
below from the project root. Use uv 0.13.6 to match the Dockerfiles. The default
lock targets Linux x86-64 with Python 3.12. Use `--no-sync` when editing the lock
from Windows or macOS. Run application code in the containers.

## Start a project

```sh
aigear-init --name my_project --pipeline_versions v1,v2
cd my_project
```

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
the project root. See [Manual migration](dependency-migration.md)
to move an existing project.

See [Choose an Aigear source](#choose-an-aigear-source) for the three options.

## Choose where a package belongs

| Used by | Edit | uv selector |
| --- | --- | --- |
| Both environments | `uv_env/pyproject.toml` | `--project uv_env` |
| Training | `uv_env/pl/pyproject.toml` | `--project uv_env --package aigear-pl` |
| Serving | `uv_env/ms/pyproject.toml` | `--project uv_env --package aigear-ms` |

Keep the dependency on `aigear-common` in both members. Declare libraries
required to deserialize trained models in the common project. The default
workspace leaves the choice of ML framework to you. The following examples
are independent.

```sh
uv add --project uv_env "numpy==2.4.2" "scikit-learn==1.8.0" --no-sync
uv add --project uv_env --package aigear-pl optuna --no-sync
uv add --project uv_env --package aigear-ms fastapi --no-sync

uv remove --project uv_env --package aigear-ms fastapi --no-sync
uv remove --project uv_env --package aigear-pl optuna --no-sync
uv remove --project uv_env numpy --no-sync
```

Removing a direct dependency can leave it installed through another package.
For example, the Aigear SDK also depends on gRPC packages.

## Review and update the lock

After a manual TOML edit, run `uv lock --project uv_env`. To update Aigear,
edit the exact pin in the root TOML to the desired published version first.
Choose the scope of each upgrade deliberately.

```sh
# Update one package within the declared constraints
uv lock --project uv_env --upgrade-package scipy

# Refresh all permitted versions
uv lock --project uv_env --upgrade

# Validate without rewriting
uv lock --project uv_env --check
git diff -- uv_env
```

Review indirect changes even for a single member update. Commit the TOML
files and generated lock together. Keep virtual environments and caches
out of source control.

## Build and verify

```sh
docker compose -f docker-compose-pl.yml build
docker compose -f docker-compose-ms.yml build
docker compose -f docker-compose-pl.yml run --rm pipeline_training /opt/venv/pl/bin/python -V
docker compose -f docker-compose-ms.yml run --rm model_service /opt/venv/ms/bin/python -V
```

Both Dockerfiles copy all workspace manifests and the lock into `/uv_env`.
Each runs `uv sync --locked --no-dev` with its own member and
`UV_PROJECT_ENVIRONMENT`. BuildKit caches downloads. Source-only changes
can reuse the dependency layer. Keep all members visible in both Docker
build contexts and in the Cloud Build source. Cloud Build uses the same
Dockerfiles with BuildKit enabled.

Rebuild both images when common versions change. Train a small model, load
it in the service, and compare predictions on known inputs. Test previously
deployed models before rolling out a library upgrade. A common lock alone
does not guarantee compatibility with a model saved by an older build.

## Change Python or uv

The templates pin Python 3.12.16 slim Bookworm and uv 0.13.6 by digest.
For a Python change, update both base image tags and digests, the
`UV_PYTHON` executable paths and all three `requires-python` ranges.
For a uv change, update the `COPY --from` references in both Dockerfiles
and use the same uv release locally. Check package availability on the
target platform, regenerate the lock, rebuild both images and repeat the
model test. Changes to distributed templates do not update existing projects.

## Add environments

Pipeline versions can share `venv_pl: pl` and `model_service.venv_ms: ms`.
For an additional training environment, copy `uv_env/pl` to `uv_env/pl_v2`,
rename that member to `aigear-pl-v2` and add `pl_v2` to the root members.
Keep the shared source reference. Add this block before the application copy
in `Dockerfile.pl` and set the relevant pipeline's `venv_pl` to `pl_v2`. If you run that pipeline
with Compose, update its command path to `/opt/venv/pl_v2/bin/aigear-task` and
select the matching version.

```dockerfile
ENV VENV_PL_V2=${VENV_BASE}/pl_v2
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=${VENV_PL_V2} \
    uv sync --project /uv_env --package aigear-pl-v2 --locked --no-dev \
 && test -x ${VENV_PL_V2}/bin/aigear-task
```

Repeat for serving with a distinct member, path and `model_service.venv_ms`.
Regenerate the lock. If the sets of constraints cannot resolve together,
manage separate workspaces with their own locks and Docker build steps.

## Choose an Aigear source

```sh
aigear-init --name demo --pipeline_versions v1,v2 --dev
cd demo
```

The generated `[tool.uv.sources]` table includes two commented examples.
Edit and uncomment one entry for a checkout or wheel. Leave both commented
for PyPI. Keep only one table header in the file.

Pick **one** option below. Edit the existing dependency in
`uv_env/pyproject.toml`. If an earlier initialization pinned an unpublished
development build, replace that pin first. Re-running initialization preserves it.
Do not run `uv add` or `uv lock` until the source is configured.

### 1. Reference a local checkout

Use `"aigear"` in the root dependencies and add this entry to the root TOML.

```toml
[tool.uv.sources]
aigear = { path = "../../../aigear" }
```

The path is relative to `demo/uv_env/`. This example assumes sibling
repositories `aigear/` and `aigear_sklearn_pipeline/` with `demo/` inside
the latter. Point to the repository root containing `pyproject.toml`, not
`src/aigear/`. All machines resolving the lock need that checkout.
The generated Docker context excludes external directories. For the supplied
Dockerfiles use option 2 or 3 before building and regenerate the lock.

### 2. Build your own wheel

Run `uv build --wheel` from the Aigear checkout. Copy the resulting
`dist/*.whl` file into `demo/wheels/`.

For an unpublished version, put the wheel in a project-level `wheels/`
directory. Match the Aigear pin to the wheel version in `uv_env/pyproject.toml`.
For example, for `aigear==0.3.0`, add this source to the root project.

```toml
[tool.uv.sources]
aigear = { path = "../wheels/aigear-0.3.0-py3-none-any.whl" }
```

Insert `COPY wheels/ /wheels/` before the sync step in both Dockerfiles.
Regenerate the lock and check the wheel hash after replacing a build.
The generated Git ignore rules exclude wheels. Provide the identical
artifact to Cloud Build before Docker starts, or use a published package.
To switch back, remove the source and copy steps, set a published pin,
and regenerate the lock.

### 3. Use a published PyPI release

Remove the Aigear entry from `[tool.uv.sources]` and remove any wheel copy
steps. Replace the dependency with `"aigear==X.Y.Z"`, substituting an actual
published version. Check available versions with `python -m pip index versions aigear`.
Verify the release supports `aigear-task workflow --version NAME` without
`--step`. For example, 0.2.1 requires separate steps.

### Lock after configuring the source

```sh
uv lock --project uv_env
uv lock --project uv_env --check
```

If uv reports an unavailable development version for Linux while you are on
Windows, inspect the Aigear pin and source first. The Linux marker belongs to
the target images.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| uv executable missing | Install uv on PATH and run the lock command in the project. |
| Aigear version unavailable | Check the package index and exact version, or supply a matching wheel. |
| Missing member in Docker | Check the build context and both Dockerfile-specific ignore files. |
| Stale lock | Run the lock command, review the diff and commit it. |
| Incorrect runtime path | Compare the literal environment names in both Dockerfiles with the pipeline configuration. |
| Model fails to load | Compare the training lock with the deployed image and test the original model against the proposed environment. |
