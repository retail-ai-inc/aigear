"""Explicit live exercise. Use two empty disposable buckets and a copied sklearn project."""

from pathlib import Path
import json
import sys
from aigear import AssetManager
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
    service.scaler_model, service.logistic_model = (
        service._load_model(paths[name]) for name in (SCALER, MODEL)
    )
    data = load_breast_cancer()
    score = float(
        (service.logistic_model.predict(service.scaler_model.transform(data.data)) == data.target).mean()
    )
    assert score > 0.95
    assert service.predict({"features": data.data[0].tolist()}) == [0]
    return score


def run(action):
    if not __debug__:
        raise RuntimeError("Live acceptance requires Python assertions enabled")
    config = AigearConfig.get_config()
    with AssetManager.from_config(V) as a:
        if not (
            a.bucket_on
            and a.bucket_name != a._release_name
            and a.bucket_name.startswith("aigear-sklearn-")
            and a._release_name.startswith("aigear-sklearn-")
        ):
            raise RuntimeError("Use two distinct disposable aigear-sklearn-* buckets")
        if action == "train":
            steps = dict(fetch_data=fetch_data, preprocessing=feature_processing, training=train_model)
            assert run_local_pipeline(V, config, list(steps), lambda k: steps[k](V)) == "succeeded"
            snap = a.register(tags={"algorithm": "logistic_regression"})
            assert a.list(tags=snap.tags)[0].run_id == snap.run_id
            print("registered", snap.run_id)
        elif action == "evaluate":
            selection = dict(snapshot_id=a.list()[0].run_id, extra_files=[EXTRA])
            plan = a.publish_to_release_bucket(**selection, dry_run=True)
            paths = {}
            for f in plan.files:
                paths[f.path] = Path(f.path)
                a._bucket.download(f.source.key, paths[f.path], generation=f.source.generation)
            score = evaluate(paths)
            Path("approval.json").write_text(
                json.dumps(dict(**selection, expected_plan_id=plan.plan_id, score=score))
            )
            print("evaluated", plan.plan_id, score)
        elif action == "publish":
            selection = json.loads(Path("approval.json").read_text())
            assert selection.pop("score") > 0.95
            assert selection["snapshot_id"] != a.list()[0].run_id
            result = a.publish_to_release_bucket(**selection)
            assert all(f.source.snapshot_id == selection["snapshot_id"] for f in result.files)
            selection.pop("expected_plan_id")
            assert a.publish_to_release_bucket(**selection).status == "unchanged"
            print("published", result.operation_id)
        elif action == "update":
            result = a.publish_to_release_bucket(extra_files=[EXTRA])
            assert (
                result.backup_uri and a.publish_to_release_bucket(extra_files=[EXTRA]).status == "unchanged"
            )
            print("updated", result.operation_id)
        elif action in {"rollback", "repair"}:
            plan = a.rollback_release(dry_run=True)
            if action == "repair":
                assert plan.missing_current == (MODEL,)
            result = a.rollback_release(expected_plan_id=plan.plan_id)
            assert all(
                f.source.snapshot_id == json.loads(Path("approval.json").read_text())["snapshot_id"]
                for f in result.files
            )
            print("rolled back", result.operation_id, "missing", plan.missing_current)
        elif action == "external":
            plan = a.publish_to_release_bucket(
                source={MODEL: MODEL, SCALER: SCALER}, dry_run=True, path="external"
            )
            a.publish_to_release_bucket(
                source={MODEL: MODEL, SCALER: SCALER}, expected_plan_id=plan.plan_id, path="external"
            )
            with a.read_release_files(path="external") as group:
                print("external", evaluate(group.files))
        elif action == "lifecycle":
            run_id = json.loads(Path("approval.json").read_text())["snapshot_id"]
            tags = {"algorithm": "logistic_regression"}
            assert [item.run_id for item in a.retire(1).retired] == [run_id]
            assert a.get(run_id).tags == tags and a.get(run_id).location == "trash"
            a.restore(run_id)
            assert a.get(run_id).tags == tags and a.get(run_id).location == "assets"
            print("restored registration", run_id)
        elif action == "cross":
            selection = dict(source=f"gs://{a.bucket_name}/running/{V}/training/", path="canary")
            plan = a.publish_to_release_bucket(**selection, dry_run=True)
            assert [f.path for f in plan.files] == [MODEL]
            Path("canary.json").write_text(plan.model_dump_json())
            print("cross-bucket plan", plan.plan_id)
        elif action == "serve":
            with a.read_release_files() as group:
                assert set(group.files) == {MODEL, SCALER}
                print("served", group.manifest_generation, evaluate(group.files))
        else:
            raise ValueError("Unknown action")


if __name__ == "__main__":
    run(sys.argv[1])
