# Sklearn pipeline tutorial

Train a logistic regression model on the sklearn breast cancer dataset, serve the model and its fitted scaler together, then optionally deploy the same pipeline on GKE. The local path needs Python 3.12, uv and Docker Compose with BuildKit. You can complete it without a cloud account.

Create a fresh project and use the configuration and four Python modules below. You can run the entire local example from the published package with a compatible version of the asset and workflow APIs.

| Stage | Reads | Produces |
| --- | --- | --- |
| `fetch_data` | Bundled sklearn dataset | `dataset/breast_cancer.pkl` |
| `preprocessing` | Dataset | `features/features_data.pkl` and `features/scaler_model.pkl` |
| `training` | Scaled training and test data | `training/logistic_regression.pkl`, a registered snapshot and, on GCS, a release containing the model and scaler |
| `model_service` | One verified group of files | Predictions on port 50051 and gRPC Health on 50052 |

## 1. Prepare a fresh project

In a dedicated Python 3.12 environment, install the published `aigear` package. Run these commands from the directory where you want to create the project.

```sh
python -m pip install -U aigear
aigear-init --name aigear_sklearn_pipeline --pipeline_versions logistic_regression
cd aigear_sklearn_pipeline
```

With a stable release, `aigear-init` pins the installed `aigear` version in `uv_env/pyproject.toml` and generates `uv_env/uv.lock`. Keep the generated Dockerfiles. Both images install the package from the shared lock.

This tutorial requires a release that supports nested bucket settings, `AssetManager.read_release_files()` and a full workflow without `--step`. See [package compatibility](dependency-management.md#choose-an-aigear-source) if you have an older installation.

Add NumPy and scikit-learn to the shared workspace so training and serving use the same versions.

```sh
uv add --project uv_env --no-sync "numpy==2.4.2" "scikit-learn==1.8.0"
uv lock --project uv_env --check
```

## 2. Configure local storage

Save the [complete sklearn JSON](configuration.md#4-complete-envjson-example) as `env.json` in the project root. The example sets `aigear.gcp.bucket.on` to `false` for local storage. Keep the bucket names in place. Aigear uses the training bucket name as a local directory. Leave `env.json` out of Git.

The example reads settings through `AppConfig` directly. If you prefer typed
configuration, you can [generate a schema](cli-reference.md#aigear-env-schema).
Restart running processes after changing `env.json`.

## 3. Implement the pipeline

Save each module under `src/pipelines/logistic_regression/` using the relative
paths below. The import paths match the configuration in step 2. Only
deserialize artifacts from trusted sources.

### `fetch_data/data_from_sklearn.py`

Load the dataset, write it to the path provided by Aigear and call
`upload()` to save it in the configured storage backend.

```python
import pickle

from sklearn.datasets import load_breast_cancer

from aigear import AssetManager, AssetType
from aigear.common.config import AppConfig


def fetch_data(pipeline_version):
    data = load_breast_cancer()
    config = AppConfig.pipeline(pipeline_version)
    name = config["fetch_data"]["parameters"]["data_file_name"]

    with AssetManager.from_config(pipeline_version) as assets:
        dataset = assets.switch(AssetType.DATASET)
        path = dataset.get_local_path(name)
        path.write_bytes(pickle.dumps(data))
        dataset.upload(name)
```

### `preprocessing/feature_processing.py`

When this step calls `download()`, Aigear automatically records which file
it read from `fetch_data`. Fit the scaler on the training split only, then
save both the scaled data and the fitted scaler.

```python
import pickle

from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

from aigear import AssetManager, AssetType
from aigear.common.config import AppConfig


def feature_processing(pipeline_version):
    config = AppConfig.pipeline(pipeline_version)
    params = config["preprocessing"]["parameters"]
    with AssetManager.from_config(pipeline_version) as assets:
        dataset = assets.switch(AssetType.DATASET)
        path = dataset.download(config["fetch_data"]["parameters"]["data_file_name"])
        data = pickle.loads(path.read_bytes())
        x, test, y, labels = train_test_split(
            data.data, data.target, test_size=0.2, random_state=42, stratify=data.target
        )
        scaler = StandardScaler().fit(x)
        rows = [scaler.transform(x), scaler.transform(test), y, labels]
        features = assets.switch(AssetType.FEATURES)
        for name, value in [(params["feature_file_name"], rows), (params["scaler_model"], scaler)]:
            features.get_local_path(name).write_bytes(pickle.dumps(value))
            features.upload(name)
```

### `training/train.py`

```python
import pickle

from sklearn.linear_model import LogisticRegression

from aigear import AssetManager, AssetType
from aigear.common.config import AppConfig


def train_model(pipeline_version):
    config = AppConfig.pipeline(pipeline_version)
    params = config["preprocessing"]["parameters"]
    with AssetManager.from_config(pipeline_version) as assets:
        path = assets.switch(AssetType.FEATURES).download(params["feature_file_name"])
        x, test, y, labels = pickle.loads(path.read_bytes())
        model = LogisticRegression(max_iter=1000, random_state=42).fit(x, y)
        print("Accuracy", model.score(test, labels))
        training = assets.switch(AssetType.TRAINING)
        name = config["training"]["parameters"]["logistic_model"]
        training.get_local_path(name).write_bytes(pickle.dumps(model))
        training.upload(name)
        assets.register_snapshot()
        assets.publish_model(extra_files=["features/" + params["scaler_model"]])
```

Register after the last upload. Publication includes the scaler explicitly because it belongs to `features/`. Local publication returns `skipped` and serving reads the latest sealed snapshot. GCS publication changes the live release. For a separate approval step, follow the [model release guide](asset-management.md#evaluate-and-release) before scheduling deployment.

### `model_service/logistic_regression_service.py`

```python
import pickle

from aigear import AssetManager
from aigear.common.config import AppConfig


class ModelService:
    def __init__(self):
        version = "logistic_regression"
        config = AppConfig.pipeline(version)
        scaler_name = config["preprocessing"]["parameters"]["scaler_model"]
        model_name = config["training"]["parameters"]["logistic_model"]
        with AssetManager.from_config(version) as assets:
            with assets.read_release_files() as group:
                self.scaler = pickle.loads(group.files[scaler_name].read_bytes())
                self.model = pickle.loads(group.files[model_name].read_bytes())
                self.aigear_release_id = getattr(group.manifest, "operation_id", None)

    def predict(self, data):
        rows = self.scaler.transform([data["features"]])
        return self.model.predict(rows).tolist()
```

Load both objects before the temporary paths expire. A missing file, invalid release or failed decode should fail startup. The server uses `aigear_release_id` for the optional `aigear-release-id` response trailer.

## 4. Train and serve locally

```sh
docker compose -f docker-compose-pl.yml run --build --rm pipeline_training
docker compose -f docker-compose-ms.yml up --build -d
docker compose -f docker-compose-ms.yml logs model_service
```

Wait for successful training before starting the service. The PL command runs all three Python steps as one run. The MS command starts `aigear-task grpc` separately. Both containers must share the complete `asset/` tree, including `.aigear-local/`. The generated Compose files mount the same project directory at `/pl` for training and `/ms` for serving.

Send a request with all 30 features in dataset order from the host. Run this example in a POSIX shell.

```sh
python - <<'PY'
from aigear.service.grpc.protos import grpc_pb2
from aigear.service.grpc.round_robin import RoundRobinClient

request = grpc_pb2.MLRequest()
request.request.update({"features": [
    14.25, 19.50, 92.30, 630.0, 0.098, 0.110, 0.095, 0.055, 0.180, 0.062,
    0.320, 1.250, 2.500, 30.0, 0.0065, 0.025, 0.030, 0.012, 0.020, 0.0038,
    16.20, 25.00, 105.0, 760.0, 0.130, 0.260, 0.280, 0.120, 0.290, 0.085
]})
with RoundRobinClient("localhost") as client:
    reply = client.predict(request, timeout=5)
    print(list(reply.response["response"]))
PY
```

Expect a single class value, 0 or 1. Compare against the same fitted scaler and model when checking correctness. The host exposes 50051. Probe port 50052 is internal to the container. Stop Compose before exposing the same prediction port through local Kubernetes.

```sh
docker compose -f docker-compose-ms.yml down
```

## 5. Deploy to Docker Desktop Kubernetes

Keep local storage enabled. Fill in `aigear.gcp.gcp_project_id` so the generated Artifact Registry image path has a project component. Check the repository and image names. Generate YAML for this machine and build the matching image locally.

```sh
aigear-model --version logistic_regression --local --yaml
aigear-image --create --dockerfile_path Dockerfile.ms
aigear-model --version logistic_regression --local --deploy
service=aigear-sklearn-pipeline-logistic-regression-service
kubectl rollout status "deployment/$service"
kubectl get service "$service" "$service-rr"
kubectl get endpointslices -l "kubernetes.io/service-name=$service-rr"
```

The generated manifest uses `imagePullPolicy: Never`. Confirm the cluster can see that exact local tag and the host `asset/` path mounted at `/ms/asset`. The local deploy command switches kubectl to `docker-desktop`. With Compose builds you can instead set `AIGEAR_MS_IMAGE` to the manifest's image before building.

Both probes in the sklearn configuration use gRPC Health on 50052. The ordinary Service and the headless `-rr` Service route predictions on 50051. To exercise per-Pod routing, use more than one Ready replica and run a long-lived client inside the cluster. See [prediction and routing checks](troubleshooting-logs.md#verify-sklearn-serving).

## 6. Schedule a staging run on GCP

These steps create or change cloud resources and may incur charges. Use an isolated staging project with the required permissions. Configure `gcloud`, `kubectl` and application credentials for the intended project. Review `env.json` before provisioning.

1. Set `environment` to `staging` and `aigear.gcp.bucket.on` to `true`. Use separate training and release buckets and replace example names. Check the region, service account, topic, cluster, image tags and cron schedule. The tutorial configuration assumes the VM images already exist. Enable `pre_vm_image.on` if Aigear must create them.
2. Use the same `aigear` package version for the CLI and both images. Provision the required resources with `aigear-infra --create`. For an existing Function, follow the [source redeployment procedure](troubleshooting-logs.md#redeploy-existing-cloud-function-source). Rebuild both images after switching storage. Protect access to images containing `env.json`.
3. Generate the staging manifest **before** building the MS image. The deployment VM extracts it from the image. Back up custom changes before using `--yaml`.

```sh
aigear-model --version logistic_regression --staging --yaml
aigear-image --create --all --push
steps=fetch_data,preprocessing,training,model_service
aigear-scheduler --create --version logistic_regression --scope full --step_names "$steps" --env staging
aigear-scheduler --status --version logistic_regression
```

For an existing job, use `--update` with the same version, scope, steps and environment. Verify the stored image references, train and release buckets, topic and time zone. When ready to start an immediate run, use the commands below. A manual run does not verify the cron schedule.

```sh
aigear-scheduler --run --version logistic_regression
aigear-task history --version logistic_regression --limit 20
aigear-task status --version logistic_regression --json
aigear-logs --version logistic_regression --run-id RUN_ID --format concise
```

Replace `RUN_ID` with the actual ID. In a full run the deployment guard requires the committed release to belong to this run. It pins the image digest and release operation ID, checks Deployment readiness and rechecks the release. Verify a real prediction and its release trailer separately. Use the [troubleshooting guide](troubleshooting-logs.md) for incomplete handoffs, uncertain applies and probe failures.

If you need to reproduce a run against a specific dataset, see
[advanced external input tracking](asset-management.md#advanced-external-input-tracking).
