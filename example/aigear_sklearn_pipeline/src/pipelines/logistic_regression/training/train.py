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