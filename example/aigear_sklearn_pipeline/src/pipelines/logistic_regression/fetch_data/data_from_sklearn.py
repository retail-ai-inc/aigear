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
