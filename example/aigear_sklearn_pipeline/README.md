# Train and serve a scikit-learn model with Aigear

This example trains logistic regression on scikit-learn's bundled breast cancer
dataset and serves predictions over gRPC. The local run needs no cloud account.

The [full sklearn tutorial](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/tutorial.md) walks through the code and
deployment options. This directory already contains the pipeline and client.
Run the commands below from this directory without running `aigear-init`.

## 1. Prepare the dependencies

Use an activated Python 3.12 environment, uv 0.13.6 and Docker Compose with
BuildKit for Linux AMD64. The training and serving images share
[one workspace](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/uv_env/pyproject.toml). Both builds require a local
`uv_env/uv.lock`.

**While Aigear 0.3.0 is unpublished**, put a compatible Aigear wheel in
`uv_env/`. Both Dockerfiles copy that directory before installing dependencies.
Replace the filename below with the actual wheel filename. Run these commands
in a local working copy because `uv add` updates the workspace manifest.

```sh
python -m pip install "uv==0.13.6" ./uv_env/aigear-VERSION-py3-none-any.whl
uv add --project uv_env --no-sync ./uv_env/aigear-VERSION-py3-none-any.whl
```

Check that the manifest points to the wheel relative to `uv_env/` and that
its version requirement matches the wheel. Keep the wheel and local source
changes out of commits. See the [dependency guide](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/dependency-management.md#development-and-testing-only).

**Once your index provides Aigear 0.3.0**, use the original manifest and run
`python -m pip install "uv==0.13.6" "aigear==0.3.0"` instead of the wheel steps.

For either source, generate and check the lock before building.

```sh
uv lock --project uv_env
uv lock --project uv_env --check
```

## 2. Configure a local run

Run this snippet in Python from the example directory. It creates `env.json`
from [the sample](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/env.sample.json) and refuses to overwrite an existing file.
If you already have one, apply the same settings manually.

```python
import json
from pathlib import Path

config = json.loads(Path("env.sample.json").read_text(encoding="utf-8"))
gcp = config["aigear"]["gcp"]
gcp["bucket"]["on"] = False
gcp["logging"] = False
pipeline = config["pipelines"]["logistic_regression"]
pipeline.pop("runtime", None)
pipeline["fetch_data"].pop("external_inputs", None)
with Path("env.json").open("x", encoding="utf-8") as output:
    json.dump(config, output, indent=2)
```

Keep the bucket names because Aigear uses them for local paths. The dataset
ships with scikit-learn, so this run skips the sample's external input
resolver. The included fetch module has no `resolve_input` function.

**Keep credentials out of this configuration.** Both Dockerfiles copy
`env.json` into the image when present, even though Git ignores it.

## 3. Train the model

```sh
docker compose -f docker-compose-pl.yml run --build --rm pipeline_training
```

The training container runs three steps in order.

| Step | What to look for under `asset/` |
| --- | --- |
| [Fetch](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/src/pipelines/logistic_regression/fetch_data/data_from_sklearn.py) | The bundled dataset in `dataset/breast_cancer.pkl` |
| [Preprocess](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/src/pipelines/logistic_regression/preprocessing/feature_processing.py) | A stratified 80/20 split in `features/features_data.pkl` and a scaler fitted on training rows in `features/scaler_model.pkl` |
| [Train](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/src/pipelines/logistic_regression/training/train.py) | The fitted model in `training/logistic_regression.pkl` and a registered snapshot |

Check for `Accuracy` and a successful exit. Keep the entire `asset/` directory,
including hidden metadata. The [service](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/src/pipelines/logistic_regression/model_service/logistic_regression_service.py)
loads the matching scaler and model together from this shared directory.

## 4. Serve and test a prediction

```sh
docker compose -f docker-compose-ms.yml up --build -d
docker compose -f docker-compose-ms.yml logs -f model_service
```

Wait for `All prediction workers ready`. Press Ctrl+C to leave the log viewer.
Run the [client](https://github.com/retail-ai-inc/aigear/blob/HEAD/example/aigear_sklearn_pipeline/req.py) on the host while the service is running.

```sh
python req.py --host localhost --count 1
```

The client sends 30 features to port 50051. Look for `Model prediction results:`
and a single class value of 0 or 1 under `number_value`. If you retrain,
restart the service to load the new model and scaler.

Stop the service when finished.

```sh
docker compose -f docker-compose-ms.yml down
```

To continue, follow the tutorial for [Docker Desktop Kubernetes](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/tutorial.md#5-deploy-to-docker-desktop-kubernetes)
or [GCP staging](https://github.com/retail-ai-inc/aigear/blob/HEAD/docs/tutorial.md#6-schedule-a-staging-run-on-gcp).
