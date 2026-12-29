"""Opt-in Windows transfer benchmark. Use a dedicated disposable GCS bucket."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import psutil
from aigear.db.bucket import RealGCS
from aigear.db.storage_common import file_digest


def measure(bucket, size):
    client = RealGCS(None, bucket)
    key = "benchmark/" + uuid4().hex
    with TemporaryDirectory() as directory:
        source = Path(directory) / "input"
        with source.open("wb") as stream:
            stream.truncate(size << 20)
        proc = psutil.Process()
        baseline = proc.memory_info().rss
        meta = client.upload(source, key, if_generation_match=0)
        try:
            dest = source.with_name("output")
            client.download(key, dest, generation=meta.generation)
            assert file_digest(source) == file_digest(dest) == (meta.size, meta.crc32c)
            print((proc.memory_info().peak_wset - baseline) / 2**20)
        finally:
            client.delete(key, if_generation_match=meta.generation)
            client.close()


if __name__ == "__main__":
    bucket = os.environ["AIGEAR_BENCH_BUCKET"]
    if len(sys.argv) > 1:
        measure(bucket, int(sys.argv[1]))
    else:
        peaks = []
        for size in (128, 2048):
            peak = float(subprocess.check_output([sys.executable, __file__, str(size)]))
            print(size, peak, flush=True)
            peaks.append(peak)
        assert peaks[1] - peaks[0] <= 40
