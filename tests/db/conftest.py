import pytest
from tests.gcs_service import GCSService
from aigear.db.bucket import RealGCS, LocalGCSMock

@pytest.fixture(params=["local", "gcs"])
def stores(request, tmp_path, monkeypatch):
    if request.param == "local":
        return (LocalGCSMock("p", tmp_path / "source"),
                LocalGCSMock("p", tmp_path / "destination"))
    service = GCSService(monkeypatch)
    return RealGCS("p", "source"), RealGCS("p", "destination")


@pytest.fixture
def gcs_service(monkeypatch):
    return GCSService(monkeypatch)
