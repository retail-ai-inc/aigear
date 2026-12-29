<div align="center">

# Cloud-Native ML Deployment & Automation Framework

[**Installation**](#installation) · [**Quick Start**](#quick-start) · [**Documentation**](docs/README.md) · [**Tutorial**](docs/tutorial.md) · [**Architecture**](docs/architecture.md) · [**CLI Reference**](docs/cli-reference.md) · [**Configuration Guide**](docs/configuration.md)

</div>

## What is Aigear?

Aigear is a Python package that closes the gap between model development and production deployment. Instead of coordinating across data science, MLOps, and DevOps teams to set up cloud infrastructure, containerize pipelines, and expose model APIs, you describe your project once in `env.json` and let Aigear handle the rest—provisioning GCP resources, building Docker images, scheduling pipeline runs on ephemeral compute, and deploying models as gRPC microservices.

---

## Installation

### Prerequisites

For the [local tutorial](docs/tutorial.md), use Python 3.12, uv and Docker Compose with BuildKit. The cloud quick start below also requires the following tools.

- **[gcloud CLI](https://cloud.google.com/sdk/docs/install)** — required for all GCP operations (infrastructure, Cloud Scheduler, Artifact Registry, etc.)
  ```bash
  gcloud auth login
  ```
- **[kubectl](https://kubernetes.io/docs/tasks/tools/)** — required only if deploying the gRPC model service to GCP Kubernetes (`aigear-model`)

### Install Aigear

```bash
pip install -U aigear
```

---

## Quick Start

### 1. Initialize a project

Install [uv](https://docs.astral.sh/uv/) on your PATH (the images use 0.13.6).
A stable CLI pins its own package version in a new project and generates
`uv_env/uv.lock` for both images. See [package compatibility](docs/dependency-management.md#choose-an-aigear-source)
for older releases and development builds.

```bash
aigear-init --name my_ml_service --pipeline_versions v1,v2
cd my_ml_service
```

This creates the following project structure:

```
my_ml_service/
├── cloudbuild/
│   └── cloudbuild.yaml
├── docs/
├── kms/
├── src/
│   └── pipelines/
│       ├── v1/
│       │   ├── fetch_data/
│       │   ├── preprocessing/
│       │   ├── training/
│       │   └── model_service/
│       └── v2/
│           ├── fetch_data/
│           ├── preprocessing/
│           ├── training/
│           └── model_service/
├── Dockerfile.pl               # Pipeline container
├── Dockerfile.pl.dockerignore
├── docker-compose-pl.yml
├── Dockerfile.ms               # Model service container
├── Dockerfile.ms.dockerignore
├── docker-compose-ms.yml
├── uv_env/
│   ├── pyproject.toml          # Shared packages
│   ├── pl/pyproject.toml       # Training
│   ├── ms/pyproject.toml       # Serving
│   └── uv.lock
├── env.sample.json
└── README.md
```

> **Two Dockerfiles:** `Dockerfile.pl` is for the training pipeline; `Dockerfile.ms` is for the gRPC model serving service.

### 2. Configure `env.json`

Copy `env.sample.json` to `env.json` and fill in your GCP project, bucket names and service account. See the [configuration guide](docs/configuration.md).

### 3. Create infrastructure

```bash
aigear-infra --create
```

### 4. Generate env schema (optional)

```bash
aigear-env-schema --generate
# Force regenerate after env.json changes
aigear-env-schema --generate --force
# Show current schema
aigear-env-schema --show
# Delete schema
aigear-env-schema --delete
```

Auto-generates a Pydantic model from your `env.json`. This gives you full type hints and IDE auto-complete when reading configuration, so you can navigate from any variable directly back to its definition in `env.json` instead of looking up string keys manually.

### 5. Implement your pipeline

Implement each stage under `src/pipelines/v1/` (e.g., `fetch_data/`, `preprocessing/`, `training/`, `model_service/`).
The generated sample includes both versions. Both Compose files select `v1`,
the first version. Adjust the import paths in `env.json` if you use different
entry points. For local workflow storage set `aigear.gcp.bucket.on` to `false`.

Add packages to the shared workspace or a single member. For example:

```bash
uv add --project uv_env numpy scikit-learn --no-sync
uv add --project uv_env --package aigear-pl optuna --no-sync
uv lock --project uv_env --check
```

Commit the TOML changes and lock together. See [Dependency management](docs/dependency-management.md)
for serving packages, custom environments and upgrades.

### 6. Build Docker images

```bash
# Build both pipeline and model service images
aigear-image --create --all

# Build and push to Artifact Registry in one step
aigear-image --create --push --all

# Push a previously built image without rebuilding
gcloud auth configure-docker REGION-docker.pkg.dev
docker push REGION-docker.pkg.dev/PROJECT/REPOSITORY/IMAGE:TAG
```

To build one image, specify `--dockerfile_path Dockerfile.pl` or `--dockerfile_path Dockerfile.ms`. The current CLI requires an action with `--push`; standalone `aigear-image --push` is not supported. `--create` requires `--dockerfile_path` or `--all`; omitting both exits with code **2** before building.

### 7. Schedule pipeline steps

Creates a Cloud Scheduler job on GCP that triggers the specified pipeline steps on a cron schedule defined in `env.json`.

```bash
aigear-scheduler --create --version v1 --step_names fetch_data,preprocessing,training
```

To trigger a run immediately, pause, or manage the job lifecycle:

```bash
aigear-scheduler --run    --version v1
aigear-scheduler --pause  --version v1
aigear-scheduler --resume --version v1
aigear-scheduler --status --version v1
```

> See `aigear-scheduler --help` or the [CLI Reference](docs/cli-reference.md#aigear-scheduler) for all available commands.

### Use the pipeline's storage settings

```python
from aigear import AssetManager, AssetType

with AssetManager.from_config("v1") as assets:
    models = assets.switch(AssetType.TRAINING)
    print(models.list_files())
```

The factory uses the runtime's project and training bucket. Set
`aigear.gcp.bucket.on` in `env.json` to `false` for local storage or `true`
for GCS. Both modes require `train_bucket.bucket_name`. Mount the entire
`asset/` directory across containers, including its hidden SQLite metadata.
See [asset management](docs/asset-management.md) for snapshots, historical
inputs and migration from earlier versions.

### Publish a verified release

Preview a sealed run with `aigear-assets register-to-release-gcs --version v1 --asset-id RUN_ID --dry-run --json`.
Review the source generations, removed files and backup impact before passing the
same selection and `--expected-plan-id` to the publishing job. Local mode returns
`skipped`. See [model release](docs/asset-management.md#model-release) for
file selection, loading and rollback.

---

> For a complete end-to-end walkthrough — from writing pipeline code and building images to deploying a gRPC model service on Kubernetes — see the **[Tutorial](docs/tutorial.md)**.

---

## Key Features

- **Infrastructure Automation**: Automatically create GCS buckets, Pub/Sub topics, Cloud Scheduler jobs, Service Accounts, and more.
- **Containerized Reproducible Runs**: Execute tasks inside predictable container environments to ensure reproducibility.
- **Scheduling & Auto-Retraining**: Support cron schedules, dependency steps, and automated retraining pipelines.
- **Versioning & Secrets**: Model versioning and configuration management with support for GCP Secret Manager.
- **Ephemeral Compute**: Launch short-lived VMs or Cloud Functions to run tasks and tear them down after completion.
- **gRPC Model Serving**: Deploy ML models as gRPC microservices locally or on GCP.

---

## Architecture

Follow a run from local training to a scheduled GKE deployment in the
[architecture guide](docs/architecture.md). It explains how Aigear tracks
step completion, publishes a model and verifies which release a Pod loads.

![Aigear Architecture](docs/images/architecture.png)

---

## Core Principles

- **Everything is a Task**: Model training, evaluation, packaging, and deployment are modeled as composable tasks.
- **Reproducible & Auditable**: Each run executes in a controlled container or ephemeral instance; configurations and outputs are traceable.
- **Least Privilege & Ephemeral Resources**: Use short-lived VMs or instances for jobs and automatically clean them up after completion to control cost and risk.
- **Centralized, Not Scattered**: Training pipeline and model service code live together under a single versioned project. Configuration, secrets, and infrastructure definitions are consolidated in one `env.json`—no more hunting across repos, scripts, and dashboards.
- **You Own the Code**: Aigear scaffolds the structure and handles infrastructure, but your pipeline logic runs as plain Python. No proprietary SDK to wrap your code in, no lock-in to a platform's execution model—making it easy to understand, extend, and debug compared to more opinionated MLOps platforms.

---

## Why Aigear?

| Scenario | Without Aigear | With Aigear |
|---|---|---|
| **Security & permissions** | No clear permission boundaries — access control becomes unmanageable as the team grows | Clear separation of two roles: **owner** (full GCP access for infrastructure provisioning, recommended to run in Cloud Shell) and **developer** (limited permissions for day-to-day pipeline work) |
| **Deploy a model** | Wait days/weeks for DevOps to provision buckets, IAM, and schedulers | Run `aigear-infra --create` — infrastructure ready in approximately 2 hours |
| **Multi-team consistency** | Each team requests resources manually; mismatched names and roles cause repeated delays | One `env.json` config shared across teams; Aigear creates what's missing and validates the rest |
| **Reproducibility** | "Works on my laptop" — Python version mismatches, scattered secrets, failed re-runs | Every pipeline runs in a versioned Docker container with validated config and automatic result logging |
| **Cost control** | Forgotten VMs run all week; surprise cloud bills | All VMs are ephemeral — spin up for the job, delete on completion; pay only for what runs |

---

## CLI Reference

See the full [CLI Reference](docs/cli-reference.md) for all commands and arguments.

| Command | Description |
|---|---|
| `aigear-init` | Initialize a new project scaffold |
| `aigear-infra` | Provision or tear down infrastructure (buckets, IAM, Pub/Sub, Cloud Build, etc.) |
| `aigear-task` | Run a pipeline step (`workflow`) or start a gRPC model server (`grpc`) |
| `aigear-scheduler` | Manage Cloud Scheduler jobs (create / update / delete / run / pause / resume) |
| `aigear-image` | Build and/or push Docker images to Artifact Registry |
| `aigear-model` | Generate YAML and manage the full lifecycle of a gRPC model service (deploy, update, delete, status) |
| `aigear-env-schema` | Generate, delete, or show the Pydantic schema derived from `env.json` |
| `aigear-kms-env` | Encrypt or decrypt `env.json` using Cloud KMS |
| `aigear-logs` | Discover pipeline runs and inspect step outcomes and failure details |

---

## Supported Platforms & Roadmap

**Currently supported:**
- **Cloud:** Google Cloud Platform (GCS, Pub/Sub, Cloud Scheduler, Cloud Functions, Compute Engine, Kubernetes Engine, Artifact Registry)
- **Compute:** Ephemeral VMs(self-terminating after each job)

**Known limitations:**
- Some commands only support creation — update operations are not yet available for all resources
- Resource management is incomplete — version tracking and lifecycle management are missing
- Pipeline orchestration is step-based only — no DAG/dependency analysis yet
- Slack configuration is reserved; built-in Slack notification delivery is not implemented
- Existing Cloud Function source is not redeployed by `aigear-infra --create` or `--update`; see the [redeployment procedure](docs/troubleshooting-logs.md#redeploy-existing-cloud-function-source)

**Planned:**
- Improve functionality
- AWS and Azure support
- DAG/task dependency parsing for controlled parallel execution
---

## Contributing & Contact

For bug reports, include the Aigear version, reproduction steps and
sanitized error messages. Remove credentials and private project data.

To run the [CI suite](.github/workflows/test.yml) from a checkout, use
Python 3.12, Node.js 24 and Bash.

```sh
python -m pip install -e ".[common,dev]"
python -m pytest tests/ -v
```

The default suite uses simulated GCS transport. The [live GCS test](tests/db/test_live_gcs_assets.py)
creates and deletes objects. Set `AIGEAR_TEST_GCS_BUCKET` only for an authorized
test bucket with application credentials. The [Docker integration test](tests/test_workspace_docker.py)
requires Docker, uv and `AIGEAR_TEST_WHEEL` pointing to a locally built package.

Tests use an isolated session directory under `.pytest_cache/tmp/`, cleaned up after the run, so they do not depend on access to a shared system temporary directory. An explicit `--basetemp` overrides this default. Tracebacks are concise by default; use `--tb=long` for full details.

- **Issues**: [GitHub Issues](https://github.com/retail-ai-inc/aigear/issues)
- **Discussions**: [GitHub Discussions](https://github.com/retail-ai-inc/aigear/discussions)

---

<div align="center">

**Built with ❤️ by Retail AI Inc.**

[Star this repo](https://github.com/retail-ai-inc/aigear/stargazers) if you find it helpful!

</div>
