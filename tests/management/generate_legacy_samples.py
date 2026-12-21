"""Generate compatibility samples in an isolated process with the released 0.3.0 wheel."""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

wheel = Path(sys.argv[1]).resolve(strict=True)
assert wheel.name == "aigear-0.3.0-py3-none-any.whl"
sys.path.insert(0, str(wheel))
from aigear import Assets
from aigear.common.asset_runtime import workflow_step
from aigear.management.asset import AssetManagement

out = Path(__file__).with_name("legacy_assets.json")
config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id="project",
    bucket=SimpleNamespace(on=False, train_bucket=SimpleNamespace(bucket_name="train"))))
previous = Path.cwd()
with tempfile.TemporaryDirectory(dir=previous) as directory:
    os.chdir(directory)
    try:
        assets = Assets("v1", project_id="project", bucket_name="train", bucket_on=False, release_bucket_name="release")
        samples = {}
        for index in (1, 2):
            with workflow_step("v1", "fit", config):
                for kind in ("feature/nested", "training"):
                    manager = AssetManagement("v1", kind, "project", "train", False)
                    name = kind.split("/")[0]+".bin"
                    manager.get_local_path(name).write_bytes(bytes([index]))
                    assert manager.upload(name) is None
            assets.register()
            assets.publish(extra_files=["feature/nested/feature.bin"])
        for store in (assets._bucket, assets._release_bucket):
            for meta in store.list_metadata():
                if meta.name.endswith("/manifest.json"):
                    samples[meta.name] = json.loads(store.read_bytes(meta.name))
        def interrupt(*args, **kwargs):
            raise OSError("interrupted")
        assets._release_bucket.copy_blob = interrupt
        try:
            assets.rollback()
        except Exception:
            pending = json.loads(assets._bucket.read_bytes("running/v1/manifest.json"))
            assert pending["pending_operation"]["kind"] == "rollback"
            samples["pending"] = pending
        assert "pending" in samples
        out.write_text(json.dumps(samples, indent=2, sort_keys=True)+"\n", encoding="utf8")
    finally:
        os.chdir(previous)

