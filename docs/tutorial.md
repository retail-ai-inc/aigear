# Sklearn pipeline tutorial

Train a logistic regression model on the sklearn breast cancer dataset, serve the model and its fitted scaler together, then optionally deploy the same pipeline on GKE. The local path needs Python 3.12, uv and Docker Compose with BuildKit. You can complete it without a cloud account.

This tutorial targets Aigear 0.3.0. The installation command below requires that release to be available on your package index. Use Linux x86-64 containers with the generated uv workspace.

| Stage | Reads | Produces |
| --- | --- | --- |
| `fetch_data` | Bundled sklearn dataset | `dataset/breast_cancer.pkl` |
| `preprocessing` | Dataset | `features/features_data.pkl` and `features/scaler_model.pkl` |
| `training` | Scaled training and test data | `training/logistic_regression.pkl`, a registered snapshot and, on GCS, a release containing the model and scaler |
| `model_service` | One verified group of files | Predictions on port 50051 and gRPC Health on 50052 |

## 1. Prepare a fresh project

Activate a dedicated Python 3.12 environment and keep it active for all host commands, including `python req.py`. Start Docker Desktop with Linux containers or another compatible Docker engine. Run these commands from the directory where you want to create the project.

```sh
python -m pip install "aigear==0.3.0" "uv==0.13.6"
aigear-init --name aigear_sklearn_pipeline --pipeline_versions logistic_regression
cd aigear_sklearn_pipeline
```

With a stable release, `aigear-init` pins the installed `aigear` version in `uv_env/pyproject.toml` and generates `uv_env/uv.lock`. Keep the generated Dockerfiles. Both images install the package from the shared lock.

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

Run training from the project root. Wait for the command to finish successfully and check the printed accuracy before starting the service.

```sh
docker compose -f docker-compose-pl.yml run --build --rm pipeline_training
```

Start the model service and follow its logs.

```sh
docker compose -f docker-compose-ms.yml up --build -d
docker compose -f docker-compose-ms.yml logs -f model_service
```

Wait for `All prediction workers ready`, then press Ctrl+C to stop following logs. The service keeps running. Training and serving share the complete `asset/` tree, including `.aigear-local/`, through the generated project mounts at `/pl` and `/ms`. Keep this tree for section 5.

### Test the local service

Save the following as `req.py` in the project root, alongside `env.json`. It sends all 30 features in dataset order.

```python
import argparse

from aigear.service.grpc.protos import grpc_pb2
from aigear.service.grpc.round_robin import RoundRobinClient
from google.protobuf.struct_pb2 import Struct


def predict(host="localhost", count=1):
    features = [
        14.25, 19.50, 92.30, 630.0, 0.098, 0.110, 0.095, 0.055, 0.180, 0.062,
        0.320, 1.250, 2.500, 30.0, 0.0065, 0.025, 0.030, 0.012, 0.020, 0.0038,
        16.20, 25.00, 105.0, 760.0, 0.130, 0.260, 0.280, 0.120, 0.290, 0.085
    ]

    payload = Struct()
    payload.update({"features": features})
    request = grpc_pb2.MLRequest(request=payload)
    with RoundRobinClient(host) as client:
        for _ in range(count):
            response = client.predict(request, timeout=5)
            print("Model prediction results:", response)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="localhost",
                        help="In-cluster: aigear-sklearn-pipeline-logistic-regression-service-rr")
    parser.add_argument("--count", type=int, default=1)
    args = parser.parse_args()
    predict(args.host, args.count)

```

Run the client from the host.

```sh
python req.py
```

Expect a single class value, 0 or 1, under `number_value`. The host exposes 50051. Probe port 50052 is internal to the container. Stop Compose before exposing the same prediction port through local Kubernetes.

```sh
docker compose -f docker-compose-ms.yml down
```

## 5. Deploy to Docker Desktop Kubernetes

### Set up local infrastructure

Install [Docker Desktop](https://docs.docker.com/desktop/) if needed. In Docker Desktop, [enable Kubernetes](https://docs.docker.com/desktop/features/kubernetes/) and wait for the cluster to start. If `kubectl` is missing from your PATH, [install the Kubernetes CLI](https://kubernetes.io/docs/tasks/tools/).

Verify that Docker is running and the local cluster is ready.

```sh
docker version
kubectl --context docker-desktop get nodes
```

Check that Docker reports a server version and the Kubernetes nodes show `Ready`. Skip `aigear-infra --create` for this section. It provisions GCP resources for section 6.

### Build and deploy the model

Keep `aigear.gcp.bucket.on` set to `false`. Set `aigear.gcp.gcp_project_id` to a lowercase placeholder such as `tutorial-local` for the local image tag. No registry push is needed. Generate YAML and build the image from the same project root used for training.

```sh
aigear-model --version logistic_regression --local --yaml
aigear-image --create --dockerfile_path Dockerfile.ms
aigear-model --version logistic_regression --local --deploy
kubectl rollout status "deployment/aigear-sklearn-pipeline-logistic-regression-service"
kubectl get service "aigear-sklearn-pipeline-logistic-regression-service" "aigear-sklearn-pipeline-logistic-regression-service-rr"
kubectl get endpointslices -l "kubernetes.io/service-name=aigear-sklearn-pipeline-logistic-regression-service-rr"
```

The generated manifest uses `imagePullPolicy: Never`. Confirm the cluster can see that exact local tag and the host `asset/` path mounted at `/ms/asset`. The local deploy command switches kubectl to `docker-desktop`.

Both probes in the sklearn configuration use gRPC Health on 50052. The ordinary Service and the headless `-rr` Service route predictions on 50051. To exercise per-Pod routing, use more than one Ready replica and run a long-lived client inside the cluster. See [prediction and routing checks](troubleshooting-logs.md#verify-sklearn-serving).

### Test and remove the deployment

Once the ordinary Service shows `localhost` under `EXTERNAL-IP`, run the `req.py` script from section 4 on the host, from the project root.

```sh
python req.py
```

Check that `Model prediction results:` contains a single class value (`0` or `1`). When you finish testing, delete the local deployment.

```sh
aigear-model --version logistic_regression --local --delete
```

## 6. Schedule a staging run on GCP

These steps create or change cloud resources and may incur charges. Use an isolated staging project with the required permissions. Configure `gcloud`, `kubectl` and application credentials for the intended project. Review `env.json` before provisioning.

### Configure staging infrastructure

Save a private copy of your local `env.json`. In the [sklearn configuration](configuration.md#4-complete-envjson-example), set the top-level `environment` to `"staging"`. Update the following settings under `aigear.gcp` from the project root.

| Setting | Value for this test |
| --- | --- |
| `gcp_project_id`, `location` | Use the isolated project ID and region. The CLI can switch the active `gcloud` project to this ID. |
| `bucket.on` | Set to `true`. Give `bucket.train_bucket.bucket_name` and `bucket.release_bucket.bucket_name` distinct, globally unique names. |
| `iam.on`, `artifacts.on` | Set both to `true`. Choose a dedicated `iam.account_name` and `artifacts.repository_name`. Set `artifacts.pl_image_name`, `artifacts.ms_image_name` and a test-specific `artifacts.image_tag`. |
| `pub_sub.on`, `cloud_function.on` | Set both to `true` so Aigear connects the topic to the function through Eventarc. Choose a dedicated `pub_sub.topic_name` and `cloud_function.function_name`. |
| `kubernetes.on` | Set to `true`. Choose a dedicated `kubernetes.cluster_name` and review the node counts. |
| `pre_vm_image.on` | Set to `true` to provision worker images in a fresh project. Leave it `false` if the required [VM images](configuration.md#214-pre-built-vm-image-pre_vm_image) already exist. |
| `cloud_build.on`, `kms.on` | Leave both `false` for this tutorial. You will build and push the images locally. |

Under `pipelines.logistic_regression.scheduler`, choose a unique `name` and check `schedule` and `time_zone` to avoid an unexpected run during testing.

### Create and verify infrastructure

Run the following checks before provisioning. Confirm the active account and review any existing resources. Resolve name collisions before continuing. Keep the staging configuration for cleanup.

```sh
gcloud auth list
aigear-infra --status
```

```sh
aigear-infra --create
aigear-infra --status
```

Check the [creation summary](cli-reference.md#aigear-infra) for failures. Confirm that both buckets, the service account, repository, cluster, topic, function and Eventarc trigger exist before scheduling. For an existing Function, follow the [source redeployment procedure](troubleshooting-logs.md#redeploy-existing-cloud-function-source).

### Build images and schedule the run

For the external IP test below, keep `pipelines.logistic_regression.model_service.grpc.service_type` at its default, `LoadBalancer`. A `ClusterIP` Service has no external IP. Restrict access to your test client and use only the sample data with this plaintext gRPC client.

Use the same `aigear` version for the CLI and both images. Rebuild both images after switching storage. Protect access to images containing `env.json`. Generate the staging manifest **before** building the MS image. The deployment VM extracts it from the image. Back up custom changes before using `--yaml`.

```sh
aigear-model --version logistic_regression --staging --yaml
aigear-image --create --all --push
```

Confirm both images were built and pushed successfully before creating the job.

```sh
aigear-scheduler --create --version logistic_regression --scope full --step_names fetch_data,preprocessing,training,model_service --env staging
aigear-scheduler --status --version logistic_regression
```

For an existing job, use `--update` with the same version, scope, steps and environment. Verify the stored image references, train and release buckets, topic and time zone. When ready to start an immediate run, use the commands below. A manual run does not verify the cron schedule.

```sh
aigear-scheduler --run --version logistic_regression
```

The job starts asynchronously. Repeat the history command until the new run appears. Copy its run ID and replace `RUN_ID` in both commands below.

```sh
aigear-task history --version logistic_regression --limit 20
```

```sh
aigear-task status --version logistic_regression --run-id RUN_ID --json
aigear-logs --version logistic_regression --run-id RUN_ID --format concise
```

Repeat the status and log checks until the run finishes. In a full run the deployment guard requires the committed release to belong to this run. It pins the image digest and release operation ID, checks Deployment readiness and rechecks the release. Use the [troubleshooting guide](troubleshooting-logs.md) for incomplete handoffs, uncertain applies and probe failures.

If you need to reproduce a run against a specific dataset, see
[advanced external input tracking](asset-management.md#advanced-external-input-tracking).

### Get the GKE Service external IP and test predictions

After the full run succeeds, connect `kubectl` to the staging cluster. Replace `CLUSTER_NAME`, `REGION` and `PROJECT_ID` with `kubernetes.cluster_name`, `location` and `gcp_project_id` from `aigear.gcp` in `env.json`.

```sh
gcloud container clusters get-credentials CLUSTER_NAME --region REGION --project PROJECT_ID
kubectl rollout status deployment/aigear-sklearn-pipeline-logistic-regression-service
kubectl get service aigear-sklearn-pipeline-logistic-regression-service
```

Read the primary Service's `EXTERNAL-IP` column. If it shows `<pending>`, repeat the last command until an IPv4 address appears. The headless `-rr` Service is for in-cluster discovery.

From the project root, run the `req.py` from section 4. Replace `EXTERNAL_IP` with that address alone. The client adds port `50051` automatically.

```sh
python req.py --host EXTERNAL_IP --count 3
```

Expect three `Model prediction results:` responses, each containing a single class value (`0` or `1`). The script sends the same sample each time. It prints predictions only. See [prediction and routing checks](troubleshooting-logs.md#verify-sklearn-serving) for additional verification.

### Remove staging resources after testing

Keep the staging `env.json` and generated manifest in place. Verify the project ID and job name. Delete the tutorial job first to prevent new scheduled runs. `aigear-infra --delete` does not manage Scheduler jobs.

```sh
aigear-scheduler --delete --version logistic_regression
aigear-scheduler --status --version logistic_regression
```

Confirm the job is absent. Wait for any in-flight runs to finish and check for remaining workflow VMs. If the model was deployed, remove its Deployment and Services while the cluster is still available.

```sh
aigear-model --version logistic_regression --staging --delete
```

**Only run the next command for resources dedicated to this test.** Deletion targets enabled resources by their configured names, including pre-existing resources. It recursively removes both buckets and their contents, deletes the image repository and GKE cluster, and removes subscriptions on the configured topic. Back up any data you need. If any target is shared, skip bulk deletion and remove only the test resources individually.

```sh
aigear-infra --delete
aigear-infra --status
```

Review the [deletion summary](cli-reference.md#aigear-infra) and confirm the test resources are gone. If cleanup fails, Aigear retains the service account. Resolve the reported failures and recheck the remaining targets before retrying. Check the staging project for leftover VMs, disks and load balancers before restoring your local `env.json` and previous `gcloud` project.
