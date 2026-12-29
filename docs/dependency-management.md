# Managing training and serving dependencies

A project has one uv workspace and two runtime environments. Run the commands
below from the project root. Use uv 0.13.6 to match the Dockerfiles. The default
lock targets Linux x86-64 with Python 3.12. Use `--no-sync` when editing the lock
from Windows or macOS. Run application code in the containers.

## Start a project

Install the published `aigear` package in a dedicated Python 3.12 environment.
Run `aigear-init` from the parent directory of your new project.

```sh
python -m pip install -U aigear
aigear-init --name my_project --pipeline_versions v1,v2
cd my_project
```

With a stable release, `aigear-init` pins the installed `aigear` version in
`uv_env/pyproject.toml`. It runs `uv lock --project uv_env` if the lock is
missing. Both generated Dockerfiles install their dependencies from that lock.
You can use the Dockerfiles as generated.

Initialization preserves existing manifests and locks. If locking fails,
the CLI exits with status 1 and leaves the files in place for a retry.
See [package selection](#choose-an-aigear-source) for version compatibility
and [migration steps](#migrate-an-existing-project-to-uv) for an existing project.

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

Generated Compose files use local project-scoped tags and `pull_policy: never`. Build before starting a service. Set `AIGEAR_PL_IMAGE` and `AIGEAR_MS_IMAGE` in the Compose environment to override the tags. For local Kubernetes, the MS tag must match the image in `grpc_deployment_local.yaml`. Alternatively, use `aigear-image --create --all` to build the configured Artifact Registry names locally.

The [sklearn tutorial](tutorial.md#1-prepare-a-fresh-project) adds
`numpy==2.4.2` and `scikit-learn==1.8.0` to the shared project. The scaffold
leaves the choice of ML libraries to you.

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

## Migrate an existing project to uv

Work on a branch. Record the current image tags, package versions and a
prediction from a known input. Keep the original dependency files and the
matching model and preprocessing files until the migration is verified.

1. Install the intended `aigear` release and run
   `aigear-init --name workspace_reference` in a separate directory. Use the
   generated `uv_env/` as the starting point for the existing project.
2. [Assign dependencies](#choose-where-a-package-belongs) to the shared,
   training and serving manifests. Check private sources and local paths.
   [Regenerate the lock](#review-and-update-the-lock) and compare resolved
   versions with the working environment.
3. Compare both Dockerfiles, Compose files and ignore rules with the reference.
   Preserve OS packages, entry points, secret handling and the paths selected
   by `venv_pl` and `model_service.venv_ms`. Include the full workspace in each
   build context, including Cloud Build. Share the complete local `asset/`
   tree between containers, including `.aigear-local/`.
4. [Build both images](#build-and-verify). Load the saved model and its
   preprocessing files, then compare the prediction with the recorded result.
   Train and serve a new model for each pipeline version. If the asset layout
   also changes, follow the [asset migration guide](asset-management.md#migration-from-legacy-versions)
   in an isolated workspace.
5. Once all consumers have switched, remove obsolete requirements and commit
   the manifests, lock and build configuration together. If verification fails,
   revert the migration together and redeploy the recorded images with their
   matching model and preprocessing files.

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

### Published package (default)

Use the `aigear` package from PyPI for the host CLI and both images. A fresh
project created with a stable CLI already has the matching dependency.
To upgrade an existing project, install the desired release on the host,
update the `aigear` pin in `uv_env/pyproject.toml` and refresh the lock.

```sh
python -m pip show aigear
uv lock --project uv_env
uv lock --project uv_env --check
```

Check that the selected release supports your configuration and commands.
For example, 0.2.1 requires legacy bucket fields and separate workflow steps.
If automatic locking selects 0.2.1, initialization adjusts the training
command but leaves the nested bucket sample unchanged. The sklearn tutorial
requires the newer asset and workflow APIs.

### Development and testing only

A local or prerelease CLI leaves `aigear` unpinned in a new project so uv can
resolve a published version. If you need to test unreleased framework changes,
`aigear-init --dev` skips automatic locking and adds commented source examples
to a new `uv_env/pyproject.toml`. Choose one before generating the lock.

- **Local checkout**. Set the `aigear` source to the framework repository
  relative to `uv_env/pyproject.toml`. Docker builds cannot read directories
  outside the build context.
- **Local wheel**. For integration tests of an unpublished package, make
  the same file available to uv and both Docker builds. Keep its relative
  path consistent with the source in `uv_env/pyproject.toml`.

To return to the published package, remove the local `aigear` source and
any test-only copy steps, set the published version and refresh the lock.
Keep the `aigear-common` workspace sources in the two member manifests.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| uv executable missing | Install uv on PATH and run the lock command in the project. |
| Aigear version unavailable | Check that the pinned version is published and available from the configured package index. |
| Missing member in Docker | Check the build context and both Dockerfile-specific ignore files. |
| Stale lock | Run the lock command, review the diff and commit it. |
| Incorrect runtime path | Compare the literal environment names in both Dockerfiles with the pipeline configuration. |
| Model fails to load | Compare the training lock with the deployed image and test the original model against the proposed environment. |
