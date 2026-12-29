"""Loopback saturation test. Run with pytest -s to print per-port results."""
import multiprocessing
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc

from aigear.service.grpc.grpc_service import _run_server
from aigear.service.grpc.protos import grpc_pb2, grpc_pb2_grpc


class SlowModel:
    def __init__(self, entered, release):
        self.entered = entered
        self.release = release

    def predict(self, request):
        if not self.release.is_set():
            self.entered.put(True)
            assert self.release.wait(20)
        time.sleep(0.02)
        return [1]


def test_health_under_load():
    ctx = multiprocessing.get_context("spawn")
    entered, release = ctx.Queue(), ctx.Event()
    with socket.socket() as first, socket.socket() as second:
        for sock in (first, second):
            sock.bind(("127.0.0.1", 0))
        address = "127.0.0.1:%d" % first.getsockname()[1]
        port = second.getsockname()[1]
    proc = ctx.Process(target=_run_server, args=(
        address, SlowModel(entered, release),
        {"health_port": port, "multi_processing": {"thread_count": 4}},
    ))
    proc.start()
    try:
        with grpc.insecure_channel(address) as shared, grpc.insecure_channel(
            f"127.0.0.1:{port}"
        ) as isolated, ThreadPoolExecutor(16) as clients:
            checks = [health_pb2_grpc.HealthStub(c).Check for c in (shared, isolated)]
            request = health_pb2.HealthCheckRequest()
            for check in checks:
                assert check(request, timeout=20, wait_for_ready=True).status == 1
            predict = grpc_pb2_grpc.MLStub(shared).Predict
            calls = [predict.future(grpc_pb2.MLRequest(), timeout=25) for _ in range(4)]
            for _ in calls:
                entered.get(timeout=5)

            def measure(call):
                start = time.perf_counter()
                try:
                    call()
                except grpc.RpcError as error:
                    if error.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                        return None
                    raise
                return 1000 * (time.perf_counter() - start)

            def probe(i):
                def run():
                    assert checks[i % 2](request, timeout=0.25).status == 1
                return measure(run)

            samples = list(clients.map(probe, range(200)))
            release.set()
            for call in calls:
                call.result()

            def predict_one(_):
                def run():
                    result = predict(grpc_pb2.MLRequest(), timeout=1)
                    assert result.response["response"][0] == 1
                return measure(run)

            with ThreadPoolExecutor(1) as background:
                def monitor():
                    results = []
                    for _ in range(100):
                        results.append(probe(1))
                        time.sleep(0.015)
                    return results
                monitoring = background.submit(monitor)
                business = list(clients.map(predict_one, range(400)))
                concurrent = monitoring.result()
            for name, values in (("shared", samples[::2]), ("isolated", samples[1::2]),
                                 ("concurrent", concurrent), ("predict", business)):
                ok = sorted(v for v in values if v is not None)
                print(name, len(ok), len(values), "p95 ms", ok[int(.95 * len(ok))] if ok else "-")
            assert samples[::2] == [None] * 100
            assert None not in samples[1::2] + concurrent + business
    finally:
        release.set()
        proc.terminate()
        proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join()
        entered.close()
