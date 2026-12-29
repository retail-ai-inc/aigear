"""Run on Windows with psutil to compare peak RSS of local asset transfers."""
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import psutil

from aigear import AssetManager
from aigear.common.asset_runtime import workflow_step


def measure(size):
    process = psutil.Process()
    config = SimpleNamespace(gcp=SimpleNamespace(gcp_project_id="test", bucket=SimpleNamespace(
        on=False, train_bucket=SimpleNamespace(bucket_name="train"))))
    with TemporaryDirectory() as root:
        previous = Path.cwd()
        os.chdir(root)
        try:
            before = process.memory_info().rss
            with AssetManager("bench", bucket_name="train", bucket_on=False) as manager:
                scope = manager.switch("training")
                with workflow_step("bench", "fit", config):
                    path = scope.get_local_path("large")
                    with path.open("wb") as stream:
                        stream.truncate(size << 20)
                    scope.upload("large")
                assert scope.download("large") == path
                snapshot = manager.register_snapshot()
                assert (Path(snapshot.uri) / "training/large").stat().st_size == size << 20
            print((process.memory_info().peak_wset - before) / 2**20)
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        measure(int(sys.argv[1]))
    else:
        peaks = [float(subprocess.check_output([sys.executable, __file__, str(n)])) for n in (128, 2048)]
        print("Peak RSS increase in MiB for 128 MiB and 2 GiB", peaks)
        assert peaks[1] - peaks[0] <= 40
