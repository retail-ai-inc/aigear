"""Long-lived synchronous Predict client for IPv4 Kubernetes headless Services."""

import logging
import math
import socket
import threading
import time
from contextlib import contextmanager

import grpc

from aigear.service.grpc.protos.grpc_pb2_grpc import MLStub

logger = logging.getLogger(__name__)


class _ServiceAddresses(tuple):
    """Keep the canonical service name from the same DNS response."""

    def __new__(cls, addresses, canonical):
        result = super().__new__(cls, addresses)
        result.canonical = canonical.rstrip(".").lower()
        return result


def _resolve(host, port):
    records = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM,
                                 0, socket.AI_CANONNAME)
    addresses = sorted({record[4][0] for record in records})
    if not addresses:
        raise OSError(f"No ready IPv4 endpoints for {host}")
    return _ServiceAddresses((f"{ip}:{port}" for ip in addresses), records[0][3] or "")


def _endpoint_present(service, address):
    """Check a CoreDNS per-endpoint A record without following search suffixes."""
    ip, port = address.split(":")
    name = f"{ip.replace('.', '-')}.{service}."
    try:
        return _resolve(name, int(port)) == (address,)
    except OSError:
        return False


class _Endpoint:
    def __init__(self, address):
        self.address = address
        self.active = 0
        self.ready = threading.Event()
        self.was_ready = threading.Event()
        self._idle = threading.Event()
        self._next_attempt = 0.0
        self._backoff = 0.5
        self.channel = grpc.insecure_channel(
            "ipv4:" + address, options=(("grpc.enable_retries", 0),
                                        ("grpc.max_reconnect_backoff_ms", 3000))
        )
        try:
            self.stub = MLStub(self.channel)
            self.channel.subscribe(self._state, try_to_connect=True)
        except BaseException:
            self.channel.close()
            raise

    def _state(self, state):
        if state == grpc.ChannelConnectivity.IDLE:
            self._idle.set()
        else:
            self._idle.clear()
        if state == grpc.ChannelConnectivity.READY:
            self.was_ready.set()
            self.ready.set()
        else:
            self.ready.clear()

    def reconnect_if_idle(self):
        # The picker never sends an RPC to an idle peer while others are
        # ready. Ask gRPC to connect without replaying any business request.
        if self.ready.is_set():
            self._next_attempt = 0.0
            self._backoff = 0.5
            return
        now = time.monotonic()
        if not self._idle.is_set() or now < self._next_attempt:
            return
        self._next_attempt = now + self._backoff
        self._backoff = min(10.0, self._backoff * 2)

        def wake(_):
            pass

        self.channel.subscribe(wake, try_to_connect=True)
        self.channel.unsubscribe(wake)


class RoundRobinClient:
    """Round-robin unary RPCs over persistent per-Pod channels, shared by threads.

    For readiness-filtered Kubernetes headless services, endpoint_dns checks
    service-scoped CoreDNS records during recovery. Disable it to rely solely
    on the service A record, e.g. with custom endpoint hostnames.
    """

    def __init__(self, host, port=50051, *, refresh_seconds=5, endpoint_dns=True):
        if not isinstance(host, str) or not host.strip() or "\x00" in host:
            raise ValueError("Invalid discovery hostname")
        if not math.isfinite(refresh_seconds) or not 0 < refresh_seconds <= threading.TIMEOUT_MAX:
            raise ValueError("refresh_seconds must be positive and finite")
        if not str(port).isascii() or not str(port).isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError("Invalid prediction port")
        self._host, self._port = host, int(port)
        self._interval = refresh_seconds
        if not isinstance(endpoint_dns, bool):
            raise TypeError("endpoint_dns must be a bool")
        self._endpoint_dns = endpoint_dns
        self._service = ""
        self._missing = {}
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._endpoints = {}
        self._cursor = 0
        self._retry_cursor = 0
        self._refresh()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self):
        while not self._closed.wait(min(self._interval, 1) if self._missing else self._interval):
            try:
                self._refresh()
            except (OSError, grpc.RpcError, RuntimeError, ValueError):
                logger.warning("gRPC refresh failed for %s", self._host, exc_info=True)

    def _recover(self, addresses, old):
        # A cached partial service RRset can outlive a container restart.
        # Only probe recently disconnected peers, never a healthy scale-in.
        service = getattr(addresses, "canonical", "")
        labels = service.split(".")
        if (not self._endpoint_dns or len(labels) < 4 or labels[2] != "svc"
                or any(not label for label in labels) or self._service != service):
            self._missing.clear()
            self._service = service
            return addresses
        removed = set(old).difference(addresses)
        if not removed and not self._missing:
            return addresses
        now = time.monotonic()
        for key in removed:
            if (key not in self._missing and old[key].was_ready.is_set()
                    and not old[key].ready.is_set()
                    and len(self._missing) < 4):
                self._missing[key] = now + 35
        recovered = []
        for key, expiry in list(self._missing.items()):
            if key in addresses or now >= expiry:
                del self._missing[key]
            elif _endpoint_present(service, key) and time.monotonic() < expiry:
                recovered.append(key)
        return tuple(sorted((*addresses, *recovered)))

    def _refresh(self):
        addresses = _resolve(self._host, self._port)
        with self._lock:
            old = self._endpoints
            if self._closed.is_set():
                return
        addresses = self._recover(addresses, old)
        for address in addresses:
            if address in old:
                old[address].reconnect_if_idle()
        if addresses == tuple(old):
            return
        # Keep surviving transports, including their HTTP/2 connections. Never
        # hold the picker lock during DNS, channel startup or channel shutdown.
        pending = {}
        try:
            for address in addresses:
                if address not in old:
                    pending[address] = _Endpoint(address)
            updated = {key: old.get(key) or pending[key] for key in addresses}
            if old and not any(ep.ready.is_set() for ep in updated.values()):
                deadline = time.monotonic() + 3
                while not any(ep.ready.is_set() for ep in updated.values()):
                    if self._closed.wait(0.05) or time.monotonic() >= deadline:
                        return
            with self._lock:
                if self._closed.is_set() or old is not self._endpoints:
                    return
                self._endpoints = updated
                pending.clear()
                retired = [ep for key, ep in old.items() if key not in updated and not ep.active]
        finally:
            for ep in pending.values():
                ep.channel.close()
        for ep in retired:
            ep.channel.close()

    @contextmanager
    def _lease(self, *, exclude=None, endpoint=False):
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("RoundRobinClient is closed")
            available = [ep for ep in self._endpoints.values()
                         if ep.address != exclude and ep.ready.is_set()]
            # On initial connection let gRPC enforce the caller's deadline.
            candidates = available
            if exclude is None and not candidates:
                candidates = list(self._endpoints.values())
            ep = None
            if candidates:
                if exclude is None:
                    ep = candidates[self._cursor % len(candidates)]
                    self._cursor += 1
                else:
                    ep = candidates[self._retry_cursor % len(candidates)]
                    self._retry_cursor += 1
                ep.active += 1
        if ep is None:
            yield None
            return
        try:
            yield ep if endpoint else ep.stub
        finally:
            with self._lock:
                ep.active -= 1
                drain = ep.active == 0 and self._endpoints.get(ep.address) is not ep
            if drain:
                ep.channel.close()

    def predict(self, request, *, timeout, metadata=None, idempotent=False, attempts=None):
        """Set idempotent=True only when duplicate execution is safe."""
        return self.predict_with_call(
            request, timeout=timeout, metadata=metadata, idempotent=idempotent, attempts=attempts
        )[0]

    def predict_with_call(self, request, *, timeout, metadata=None, idempotent=False, attempts=None):
        """Optionally retry once on a different READY peer within one deadline.

        Pass a fresh list as attempts to collect (address, status) per RPC.
        An idempotent call can be executed twice, even after CANCELLED.
        """
        if not isinstance(idempotent, bool):
            raise TypeError("idempotent must be a bool")
        if idempotent and (timeout is None or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Retry requires a finite positive timeout")
        deadline = None if timeout is None else time.monotonic() + timeout
        if idempotent and metadata is not None:
            metadata = tuple(metadata)

        def invoke(ep, budget):
            try:
                result = ep.stub.Predict.with_call(request, timeout=budget, metadata=metadata)
            except grpc.RpcError as exc:
                if attempts is not None:
                    attempts.append((ep.address, exc.code()))
                raise
            if attempts is not None:
                attempts.append((ep.address, grpc.StatusCode.OK))
            return result

        try:
            with self._lease(endpoint=True) as first:
                budget = None if deadline is None else deadline - time.monotonic()
                return invoke(first, budget)
        except grpc.RpcError as exc:
            if not idempotent or exc.code() not in (
                grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.CANCELLED
            ):
                raise
            with self._lease(exclude=first.address, endpoint=True) as other:
                remaining = deadline - time.monotonic()
                if other is None or remaining <= 0:
                    raise
                return invoke(other, remaining)

    def close(self):
        with self._lock:
            self._closed.set()
            retired = [ep for ep in self._endpoints.values() if not ep.active]
            self._endpoints = {}
        for ep in retired:
            ep.channel.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
