from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import threading
import time

import grpc
import pytest

from aigear.service.grpc import round_robin as rr
from aigear.service.grpc.protos import grpc_pb2, grpc_pb2_grpc


def test_dns_sort_and_deduplicate(monkeypatch):
    records = [(None, None, None, None, (ip, 50051))
               for ip in ("10.1.0.2", "10.1.0.1", "10.1.0.2")]
    monkeypatch.setattr(rr.socket, "getaddrinfo", lambda *args: records)
    assert rr._resolve("demo-rr", 50051) == ("10.1.0.1:50051", "10.1.0.2:50051")
    records.clear()
    with pytest.raises(OSError):
        rr._resolve("demo-rr", 50051)


def test_long_lived_client_scale_out_and_drain(monkeypatch):
    entered, resume = threading.Event(), threading.Event()

    class Backend(grpc_pb2_grpc.MLServicer):
        def __init__(self, name):
            self.name = name

        def Predict(self, request, context):
            if "block" in request.request:
                entered.set()
                assert resume.wait(10)
            context.set_trailing_metadata((("backend", self.name),))
            return grpc_pb2.MLResponse()

    with ExitStack() as stack:
        executor = stack.enter_context(ThreadPoolExecutor(8))
        addresses = []
        for name in ("A", "B", "C"):
            server = grpc.server(executor)
            grpc_pb2_grpc.add_MLServicer_to_server(Backend(name), server)
            port = server.add_insecure_port("127.0.0.1:0")
            server.start()
            stack.callback(server.stop, 0)
            addresses.append(f"127.0.0.1:{port}")

        def resolve(*args):
            return tuple(visible)

        visible = addresses[:1]
        monkeypatch.setattr(rr, "_resolve", resolve)
        client = stack.enter_context(rr.RoundRobinClient("demo-rr", refresh_seconds=0.05))
        stack.callback(resume.set)

        def call(block=False):
            request = grpc_pb2.MLRequest()
            if block:
                request.request.update({"block": True})
            _, rpc = client.predict_with_call(request, timeout=8)
            return dict(rpc.trailing_metadata())["backend"]

        def until(expected):
            limit = time.monotonic() + 5
            while time.monotonic() < limit:
                if call() == expected:
                    return
                time.sleep(0.01)
            pytest.fail(f"never reached {expected}")

        assert call() == "A"
        pending = executor.submit(call, True)
        assert entered.wait(2)
        original = client._endpoints[addresses[0]]
        visible = addresses
        until("B")
        until("C")
        assert original is client._endpoints[addresses[0]]
        counts = Counter(call() for _ in range(300))
        print("scale-out", counts)
        assert all(95 <= counts[k] <= 105 for k in "ABC")
        visible = addresses[1:]
        deadline = time.monotonic() + 5
        while tuple(client._endpoints) != resolve() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert tuple(client._endpoints) == resolve()
        until("C")
        until("B")
        counts = Counter(call() for _ in range(200))
        print("scale-in", counts)
        assert counts["A"] == 0 and abs(counts["B"] - counts["C"]) <= 4
        resume.set()
        assert pending.result(timeout=2) == "A"
        client.close()
        with pytest.raises(RuntimeError):
            call()

@pytest.mark.parametrize("host,port", [("", 50051), ("svc", True), ("svc", 50051.5), ("svc", 65536)])
def test_invalid_target(host, port):
    with pytest.raises(ValueError):
        rr.RoundRobinClient(host, port)


def test_failed_refresh_preserves_pool_and_closes_candidate(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(rr, "_resolve", lambda *_: ("127.0.0.1:50051",))
    with rr.RoundRobinClient("demo", refresh_seconds=60) as client:
        original = client._endpoints
        candidate = Mock(active=0)
        candidate.ready.is_set.return_value = False
        monkeypatch.setattr(rr, "_resolve", lambda *_: ("127.0.0.2:50051",))
        monkeypatch.setattr(rr, "_Endpoint", lambda *_: candidate)
        clock = Mock()
        clock.monotonic.side_effect = [0, 4]
        monkeypatch.setattr(rr, "time", clock)
        client._refresh()
        assert client._endpoints is original
        candidate.channel.close.assert_called_once()

        def close_during_refresh(_):
            client.close()
            candidate.ready.is_set.return_value = True
            return candidate

        monkeypatch.setattr(rr, "_Endpoint", close_during_refresh)
        client._refresh()
        assert candidate.channel.close.call_count == 2
        assert not client._endpoints


def test_same_address_restart_rejoins_without_rpc_or_dns_change(monkeypatch):
    import subprocess
    import sys

    # Separate processes reproduce worker death without sharing gRPC Core
    # handles between the server being terminated and the surviving client.
    program = """
from concurrent.futures import ThreadPoolExecutor
import grpc
import sys

server = grpc.server(ThreadPoolExecutor(2))
handler = grpc.unary_unary_rpc_method_handler(lambda request, context: b"")
server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
    sys.argv[2], {"Predict": handler}),))
port = server.add_insecure_port(sys.argv[1])
server.start()
print(port, flush=True)
server.wait_for_termination()
"""
    with ExitStack() as stack:
        def stop(process):
            process.kill()
            process.wait(timeout=5)
            process.stdout.close()

        def start(address):
            service = grpc_pb2.DESCRIPTOR.services_by_name["ML"].full_name
            process = subprocess.Popen(
                [sys.executable, "-c", program, address, service],
                stdout=subprocess.PIPE, text=True,
            )
            stack.callback(stop, process)
            port = int(process.stdout.readline())
            return process, f"127.0.0.1:{port}"

        _, a = start("127.0.0.1:0")
        server, b = start("127.0.0.1:0")
        monkeypatch.setattr(rr, "_resolve", lambda *_: (a, b))
        client = stack.enter_context(rr.RoundRobinClient("rr", refresh_seconds=0.05))
        healthy, recovering = client._endpoints.values()
        assert healthy.ready.wait(5) and recovering.ready.wait(5)
        for _ in range(2):
            for ep in (healthy, recovering):
                ep.stub.Predict(grpc_pb2.MLRequest(), timeout=3)
            stop(server)
            deadline = time.monotonic() + 3
            while recovering.ready.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not recovering.ready.is_set()
            with client._lease() as stub:
                assert stub is healthy.stub
            server, address = start(b)
            assert address == b
            assert recovering.ready.wait(35)
            with client._lease() as first, client._lease() as second:
                assert {first, second} == {healthy.stub, recovering.stub}
                second.Predict(grpc_pb2.MLRequest(), timeout=3)


def test_idle_wakeup_is_bounded_and_preserves_subscription(monkeypatch):
    from unittest.mock import Mock

    clock = Mock()
    monkeypatch.setattr(rr, "time", clock)
    channel = Mock()
    monkeypatch.setattr(grpc, "insecure_channel", lambda *a, **kw: channel)
    endpoint = rr._Endpoint("127.0.0.1:50051")
    endpoint._state(grpc.ChannelConnectivity.IDLE)
    for instant in (0, 0.1, 0.5, 0.6, 1.49):
        clock.monotonic.return_value = instant
        endpoint.reconnect_if_idle()
    assert channel.subscribe.call_count == 3
    assert channel.unsubscribe.call_count == 2
    for subscription, removed in zip(channel.subscribe.call_args_list[1:],
                                     channel.unsubscribe.call_args_list):
        assert subscription.kwargs["try_to_connect"]
        assert subscription.args == removed.args
        assert removed.args[0] != endpoint._state
    endpoint._state(grpc.ChannelConnectivity.READY)
    endpoint.reconnect_if_idle()
    assert channel.subscribe.call_count == 3
    endpoint._state(grpc.ChannelConnectivity.IDLE)
    endpoint.reconnect_if_idle()
    assert channel.subscribe.call_count == 4


@pytest.fixture
def retry_pool(monkeypatch):
    from unittest.mock import Mock

    addresses = ("a:1", "b:1", "c:1")
    monkeypatch.setattr(rr, "_resolve", lambda *_: addresses)

    def build(address):
        ep = Mock(address=address, active=0)
        ep.ready.is_set.return_value = True
        ep.stub.Predict.with_call.return_value = (address, "call")
        return ep

    monkeypatch.setattr(rr, "_Endpoint", build)
    with rr.RoundRobinClient("test", refresh_seconds=60) as client:
        yield client, list(client._endpoints.values())


class RpcFailure(grpc.RpcError):
    def __init__(self, status):
        self.status = status

    def code(self):
        return self.status


@pytest.mark.parametrize("status", [grpc.StatusCode.CANCELLED, grpc.StatusCode.UNAVAILABLE])
def test_retry_shares_deadline_and_preserves_metadata(monkeypatch, retry_pool, status):
    from unittest.mock import Mock

    client, (a, b, c) = retry_pool
    a.stub.Predict.with_call.side_effect = RpcFailure(status)
    b.ready.is_set.return_value = False
    clock = Mock()
    clock.monotonic.side_effect = [10, 10.125, 10.75]
    monkeypatch.setattr(rr, "time", clock)
    attempts = []
    md = (("key", "value"),)
    assert client.predict_with_call("r", timeout=1, metadata=iter(md), idempotent=True,
                                    attempts=attempts) == ("c:1", "call")
    a.stub.Predict.with_call.assert_called_once_with("r", timeout=0.875, metadata=md)
    b.stub.Predict.with_call.assert_not_called()
    c.stub.Predict.with_call.assert_called_once_with("r", timeout=0.25, metadata=md)
    assert attempts == [("a:1", status), ("c:1", grpc.StatusCode.OK)]
    assert a.active == b.active == c.active == 0


@pytest.mark.parametrize("mode", ["default", "expired", "no_peer", "deadline", "invalid", "both"])
def test_retry_limits(monkeypatch, retry_pool, mode):
    from unittest.mock import Mock

    client, (a, b, c) = retry_pool
    status = {"deadline": grpc.StatusCode.DEADLINE_EXCEEDED,
              "invalid": grpc.StatusCode.INVALID_ARGUMENT}.get(mode, grpc.StatusCode.UNAVAILABLE)
    first = RpcFailure(status)
    second = RpcFailure(grpc.StatusCode.CANCELLED)
    a.stub.Predict.with_call.side_effect = first
    b.stub.Predict.with_call.side_effect = second
    if mode == "no_peer":
        b.ready.is_set.return_value = c.ready.is_set.return_value = False
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 1 if mode == "expired" else 0.5]
    monkeypatch.setattr(rr, "time", clock)
    with pytest.raises(grpc.RpcError) as error:
        client.predict("r", timeout=1, **({} if mode == "default" else {"idempotent": True}))
    assert error.value is (second if mode == "both" else first)
    assert b.stub.Predict.with_call.call_count == int(mode == "both")
    c.stub.Predict.with_call.assert_not_called()
    assert a.active == b.active == c.active == 0


@pytest.mark.parametrize("timeout", [None, 0, -1, float("nan"), float("inf")])
def test_retry_needs_finite_deadline(retry_pool, timeout):
    client, _ = retry_pool
    with pytest.raises(ValueError):
        client.predict("r", timeout=timeout, idempotent=True)
    with pytest.raises(TypeError):
        client.predict("r", timeout=1, idempotent="false")


@pytest.mark.parametrize("case", [
    "rejoin", "mismatch", "multiple", "expired", "healthy", "disabled",
    "new_service", "non_k8s", "never_ready", "failure", "restored",
])
def test_endpoint_dns_recovery(monkeypatch, case):
    from unittest.mock import Mock

    host = "predict.team.svc.cluster.local"
    service = "predict"
    a, b = "10.0.0.1", "10.0.0.2"
    endpoint = "10-0-0-2." + host + "."
    records = [a, b]
    replies = []
    queries = []
    canonical = host if case != "non_k8s" else "predict.example.org"

    def resolve(name, port, *args):
        queries.append(name)
        if name == service:
            values = records
        else:
            assert name == endpoint
            if not replies:
                raise socket.gaierror("no record")
            values = replies
        return [(None, None, None, canonical, (ip, port)) for ip in values]

    def build(address):
        ep = Mock(address=address, active=0)
        ep.ready.is_set.return_value = True
        ep.was_ready.is_set.return_value = case != "never_ready"
        return ep

    import socket
    monkeypatch.setattr(rr.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(rr, "_Endpoint", build)
    clock = Mock()
    clock.monotonic.return_value = 10
    monkeypatch.setattr(rr, "time", clock)
    with rr.RoundRobinClient(service, refresh_seconds=120, endpoint_dns=case != "disabled") as client:
        healthy, failed = client._endpoints.values()
        failed.ready.is_set.return_value = case == "healthy"
        records.pop()
        if case == "new_service":
            canonical = "predict.other.svc.cluster.local"
        client._refresh()
        failed.channel.close.assert_called_once()
        assert list(client._endpoints.values()) == [healthy]
        replies.extend({"multiple": [a, b], "mismatch": [a], "failure": []}.get(case, [b]))
        if case == "expired":
            clock.monotonic.return_value = 46
        if case == "restored":
            records.append(b)
        client._refresh()
        assert client._endpoints[healthy.address] is healthy
        if case in ("rejoin", "restored"):
            assert client._endpoints[failed.address] is not failed
        else:
            assert failed.address not in client._endpoints
        if case in ("healthy", "disabled", "new_service", "non_k8s", "never_ready"):
            assert queries == [service] * 3
        if case in ("expired", "restored"):
            assert not client._missing
            assert queries.count(endpoint) == 1


def test_endpoint_dns_requires_bool():
    with pytest.raises(TypeError):
        rr.RoundRobinClient("svc", endpoint_dns="false")
