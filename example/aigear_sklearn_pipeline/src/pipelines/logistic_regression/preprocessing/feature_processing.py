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
