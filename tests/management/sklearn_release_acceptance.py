"""Explicit live exercise. Use two empty disposable buckets and a copied sklearn project."""

from pathlib import Path
import json
import sys
from aigear import AssetLocation, AssetManager, AssetType
from aigear.common.config import AigearConfig
from aigear.common.asset_runtime import run_local_pipeline
from src.pipelines.logistic_regression.fetch_data.data_from_sklearn import fetch_data
from src.pipelines.logistic_regression.preprocessing.feature_processing import feature_processing
from src.pipelines.logistic_regression.training.train import train_model
from src.pipelines.logistic_regression.model_service.logistic_regression_service import ModelService
from sklearn.datasets import load_breast_cancer

V = "logistic_regression"
EXTRA = "features/scaler_model.pkl"
MODEL = "logistic_regression.pkl"
SCALER = "scaler_model.pkl"


def evaluate(paths):
    # Only deserialize the two objects produced by this isolated training fixture.
    service = ModelService.__new__(ModelService)
    service._models = tuple(
        service._load_model(paths[name]) for name in (SCALER, MODEL)
    )
    data = load_breast_cancer()
    score = float(
        (service.logistic_model.predict(service.scaler_model.transform(data.data)) == data.target).mean()
    )
    assert score > 0.95
    assert service.predict({"features": data.data[0].tolist()}) == [0]
    return score


def register(version):
    with AssetManager.from_config(version) as assets:
        return assets.register(tags={"algorithm": "logistic_regression"})


def evaluate_snapshot(version):
    from aigear.common.asset_context import active_context
    context = active_context()
    with AssetManager.from_config(version) as assets:
        root = assets.download_snapshot()
        options = dict(asset_id=root.asset_id, source=AssetLocation.ASSETS)
        paths = {MODEL: assets.switch(AssetType.TRAINING).download(MODEL, **options),
                 SCALER: assets.switch(AssetType.FEATURES).download(SCALER, **options)}
        score = evaluate(paths)
        plan = assets.register_to_release_gcs(asset_id=root.asset_id, extra_files=[EXTRA], dry_run=True)
        inputs = context.current()[0].pending_step.inputs
        members = sorted([edge.observed_object.key, edge.observed_object.generation] for edge in inputs)
        if members != sorted([f.source.key, f.source.generation] for f in plan.files):
            raise ValueError("Evaluation and planned files differ")
        report = dict(run_id=context.run_id, version=version, asset_id=root.asset_id, generation=root.generation,
                      passed=score > 0.95, score=score, members=members, plan_id=plan.plan_id)
        metrics = assets.switch(AssetType.METRICS)
        metrics.get_local_path("evaluation.json").write_text(json.dumps(report))
        metrics.upload("evaluation.json")


def publish(version, expected_run=None):
    from aigear.common.asset_context import active_context
    context = active_context()
    with AssetManager.from_config(version) as assets:
        metrics = assets.switch(AssetType.METRICS)
        report = json.loads(metrics.download("evaluation.json").read_text())
        producer = context.current()[0].steps["evaluation"]
        if (producer.producer_run_id != (expected_run or context.run_id)
                or report["run_id"] != producer.producer_run_id or report["version"] != version
                or report["passed"] is not True):
            raise ValueError("Stale evaluation")
        options = dict(asset_id=report["asset_id"], extra_files=[EXTRA])
        plan = assets.register_to_release_gcs(**options, dry_run=True)
        if (plan.root.version != version or plan.root.asset_id != report["asset_id"]
                or plan.root.generation != report["generation"] or plan.plan_id != report["plan_id"]
                or sorted([f.source.key, f.source.generation] for f in plan.files) != report["members"]):
            raise ValueError("Evaluation no longer matches release")
        result = assets.register_to_release_gcs(**options, expected_plan_id=report["plan_id"])
        assert result.operation_id == assets.register_to_release_gcs(**options).operation_id
        print("delivery", result.operation_id, report)


STEPS = dict(fetch_data=fetch_data, preprocessing=feature_processing, training=train_model,
             register=register, evaluation=evaluate_snapshot, release=publish)


def benchmark_shards(config):
    from time import perf_counter
    import tracemalloc
    from unittest.mock import patch
    from uuid import uuid4
    from google.auth.transport.requests import AuthorizedSession
    from aigear.common.asset_runtime import workflow_step
    from aigear.management.assets import Assets
    from aigear.management.lineage import reference

    version = "shards-" + uuid4().hex[:10]
    with AssetManager.from_config(version) as writer:
        scope = writer.switch("training")
        with workflow_step(version, "training", config):
            for index in range(100):
                scope.get_local_path(str(index)).write_bytes(bytes([index]))
                scope.upload(str(index))
        root = writer.register()
        calls = []
        request = AuthorizedSession.request

        def count(session, method, url, *args, **kwargs):
            response = request(session, method, url, *args, **kwargs)
            calls.append(response.status_code)
            return response

        with AssetManager.from_config(version) as reader, patch.object(
            Assets, "_logical_snapshots", autospec=True, side_effect=Assets._logical_snapshots
        ) as resolve, patch.object(AuthorizedSession, "request", count):
            tracemalloc.start()
            start = perf_counter()
            assert reader.download_snapshot().asset_id == root.asset_id
            elapsed = perf_counter() - start
            scope = reader.switch("training")
            for index in range(100):
                path = scope.download(str(index), source=AssetLocation.ASSETS)
                assert path.read_bytes() == bytes([index])
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            resolve.assert_called_once()
            requests = len(calls)
            assert len(reference(writer._bucket, version, root.asset_id)["holders"]) == 1
        assert not reference(writer._bucket, version, root.asset_id)["holders"]
        print("shards", version, root.asset_id, requests, elapsed, peak, calls.count(412))


def run(action):
    from datetime import datetime, timezone
    import os
    from aigear.common.asset_context import RunOwnership
    from aigear.common.asset_runtime import training_bucket, workflow_step, seal_run
    config = AigearConfig.get_config()
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    with AssetManager.from_config(V) as a:
        if action == "local" and not a.bucket_on:
            run_local_pipeline(V, config, list(STEPS)[:4], lambda k: STEPS[k](V))
            print("registered", a.download_snapshot().asset_id)
            assert ModelService().predict({"features": load_breast_cancer().data[0].tolist()}) == [0]
            return
        if not (a.bucket_on and a.bucket_name != a._release_name
                and all(b.startswith("aigear-sklearn-") for b in [a.bucket_name, a._release_name])):
            raise RuntimeError("Use two disposable buckets")
        if action == "shards":
            return benchmark_shards(config)
        if action == "serve":
            with a.read_release_files() as group:
                print("served", group.manifest.root, evaluate(group.files))
            service = ModelService()
            service.reload()
            assert service.predict({"features": load_breast_cancer().data[0].tolist()}) == [0]
            return
        if action == "all":
            return run_local_pipeline(V, config, list(STEPS), lambda k: STEPS[k](V))
        bucket = training_bucket(config, V)
        owner = RunOwnership(bucket, V)
        run_id = os.environ["ACCEPTANCE_RUN"]
        if action == "fetch_data":
            owner.acquire(run_id, datetime.now(timezone.utc), expected_steps=list(STEPS), requested_steps=list(STEPS))
        current = owner.read()[0].execution
        if current.run_id != run_id or action not in STEPS:
            raise ValueError("Unexpected acceptance run")
        attempt = owner.prepare_step(run_id, current.owner_token, action)
        if not attempt:
            print("duplicate", run_id, action)
            return
        os.environ.update(AIGEAR_PIPELINE_VERSION=V, AIGEAR_TRAIN_BUCKET=a.bucket_name,
                          AIGEAR_RUN_ID=run_id, AIGEAR_OWNER_TOKEN=current.owner_token,
                          AIGEAR_STEP_NAME=action, AIGEAR_STEP_ATTEMPT_TOKEN=attempt.step_attempt_token)
        with workflow_step(V, action, config, expected_steps=list(STEPS)) as execute:
            if execute:
                STEPS[action](V)
        if action == "release":
            owner.finalize(run_id, current.owner_token, action, attempt.step_attempt_token,
                           succeeded=True, seal=lambda manifest: seal_run(bucket, manifest))
        print("committed", run_id, action)


if __name__ == "__main__":
    run(sys.argv[1])
