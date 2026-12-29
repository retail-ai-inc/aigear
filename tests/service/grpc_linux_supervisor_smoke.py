"""Linux-only smoke test for a private supervisor on loopback."""
import multiprocessing
import os
from pathlib import Path
import signal
import time

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc

from aigear.service.grpc.grpc_service import _supervise


def run():
    try:
        _supervise("127.0.0.1:35051", None, {}, 2, "127.0.0.1:35052")
    except RuntimeError as error:
        if "worker exited unexpectedly" not in str(error):
            raise
        raise SystemExit(42)


def main(fail):
    proc = multiprocessing.get_context("fork").Process(target=run)
    proc.start()
    try:
        with grpc.insecure_channel("127.0.0.1:35052") as channel:
            check = health_pb2_grpc.HealthStub(channel).Check
            for _ in range(50):
                if check(health_pb2.HealthCheckRequest(), timeout=3, wait_for_ready=True).status == 1:
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("not serving")
            children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
            assert len(children) == 2
            start = time.monotonic()
            if fail:
                os.kill(int(children[0]), signal.SIGKILL)
            else:
                proc.terminate()
            proc.join(22)
            assert proc.exitcode == (42 if fail else 0), proc.exitcode
            assert all(not Path(f"/proc/{pid}").exists() for pid in children)
            print("worker_failure" if fail else "sigterm", "PASS", round(time.monotonic()-start,3))
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(23)


if __name__ == "__main__":
    import sys
    main(sys.argv[1] == "worker")
