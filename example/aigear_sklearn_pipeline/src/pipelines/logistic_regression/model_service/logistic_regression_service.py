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
