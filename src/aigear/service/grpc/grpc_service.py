import multiprocessing
import os
import signal
import threading
import time
import platform
import sys
from concurrent import futures
from typing import Any
import gc
import grpc
from google.protobuf import struct_pb2
from google.protobuf.json_format import MessageToDict
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from sentry_sdk import init as sentry_init
from sentry_sdk.integrations.grpc.server import ServerInterceptor

from aigear.common.config import PipelinesConfig, get_environment
from aigear.service.grpc.constant import DEFAULT_GRPC_HOST, DEFAULT_GRPC_PORT, isolated_health_port
from aigear.common.loading_module import LoadModule
from aigear.common.logger import Logging
from aigear.service.grpc.grpc_package import grpc_features, thread_config
from aigear.service.grpc.protos import grpc_pb2, grpc_pb2_grpc

logger = Logging(log_name=__name__).console_logging()


class MLServicer(grpc_pb2_grpc.MLServicer):
    def __init__(self, model_instance):
        self.model_service = model_instance
        self.backend_id = os.environ.get("AIGEAR_GRPC_BACKEND_ID")

    def Predict(self, request, context):
        logger.debug("Predict function called")
        request = MessageToDict(request).get("request", {})
        model_out = self.model_service.predict(request)
        trailers = []
        if release := getattr(self.model_service, "aigear_release_id", None):
            trailers.append(("aigear-release-id", release))
        if self.backend_id:
            trailers.append(("aigear-backend-id", self.backend_id))
        if trailers:
            context.set_trailing_metadata(tuple(trailers))
        response_data = struct_pb2.Struct()
        response_data.update({"response": model_out})
        return grpc_pb2.MLResponse(response=response_data)


def _serve_health(address, workers=(), ready=()):
    """Start only after fork. A worker exit invalidates readiness for the entire pod."""
    shutdown = threading.Event()
    with futures.ThreadPoolExecutor(max_workers=2) as executor:
        server = grpc.server(executor, options=[("grpc.so_reuseport", 0)])
        status = health.HealthServicer()
        health_pb2_grpc.add_HealthServicer_to_server(status, server)
        for name in ("", "ML"):
            status.set(name, health_pb2.HealthCheckResponse.NOT_SERVING)
        if not server.add_insecure_port(address):
            raise RuntimeError(f"Cannot bind health endpoint {address}")
        server.start()
        previous = signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
        try:
            serving = False
            deadline = time.monotonic() + 90
            while not shutdown.is_set():
                if any(not worker.is_alive() for worker in workers):
                    raise RuntimeError("Prediction worker exited unexpectedly")
                if not serving and all(conn.poll() for conn in ready):
                    if any(conn.recv() != "ready" for conn in ready):
                        raise RuntimeError("Invalid prediction worker startup response")
                    for name in ("", "ML"):
                        status.set(name, health_pb2.HealthCheckResponse.SERVING)
                    serving = True
                    logger.info("All prediction workers ready, Health listening on %s", address)
                elif not serving and time.monotonic() >= deadline:
                    raise TimeoutError("Prediction workers did not start within 90 seconds")
                shutdown.wait(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            status.enter_graceful_shutdown()
            server.stop(grace=1).wait(timeout=2)
            signal.signal(signal.SIGTERM, previous)


def _run_server(bind_address: str, model_instance: Any, grpc_options: dict,
                control=None) -> None:
    """Start a server in a subprocess."""
    logger.info("Starting new server.")

    options = [
        ("grpc.so_reuseport", 1),  # Non blocking settings
    ]
    # Add keepalive
    keepalive_time = grpc_options.get("keep_alive", {}).get("time")
    keepalive_timeout = grpc_options.get("keep_alive", {}).get("timeout")
    if keepalive_time and keepalive_timeout:
        options.extend(
            [
                ("grpc.keepalive_time_ms", keepalive_time * 1000),
                # send keepalive ping every x second, default is 2 hours
                ("grpc.keepalive_timeout_ms", keepalive_timeout * 1000),
                # keepalive ping time out after x seconds, default is 20 seconds
                (
                    "grpc.keepalive_permit_without_calls",
                    True,
                ),  # allow keepalive pings when there are no gRPC calls
            ]
        )
        logger.info(
            f"gRPC has added Keepalive. interval time: {keepalive_time}s, timeout: {keepalive_timeout}s."
        )

    max_workers = grpc_options.get("multi_processing", {}).get("thread_count", 5)
    logger.info(f"Enable thread count: {max_workers}.")
    server = grpc.server(
        thread_pool=futures.ThreadPoolExecutor(max_workers=max_workers),
        interceptors=[ServerInterceptor()],
        options=options,
    )
    grpc_pb2_grpc.add_MLServicer_to_server(MLServicer(model_instance), server)

    # health check service - add this service to server
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)

    if not server.add_insecure_port(bind_address):
        raise RuntimeError(f"Cannot bind prediction endpoint {bind_address}")
    server.start()
    if control is not None or grpc_options.get("health_port") is not None:
        try:
            if control is not None:
                control.send("ready")
                # A killed worker must not leave the supervisor blocked on a
                # shared multiprocessing.Condition during shutdown.
                control.recv()
            else:
                host, port = bind_address.rsplit(":", 1)
                _serve_health(f"{host}:{isolated_health_port(grpc_options, port)}")
        finally:
            server.stop(grace=15).wait(timeout=16)
    else:
        grpc_features.wait_until_closed(server)


def _supervise(address, model, config, count, health_address):
    if count < 1:
        raise ValueError("process_count must be positive")
    controls = []
    workers = []
    try:
        for _ in range(count):
            parent, child = multiprocessing.Pipe()
            controls.append(parent)
            with child:
                worker = multiprocessing.Process(
                    target=_run_server, args=(address, model, config, child)
                )
                worker.start()
                workers.append(worker)
        _serve_health(health_address, workers, controls)
    finally:
        for writer in controls:
            try:
                writer.send("stop")
            except (BrokenPipeError, EOFError, OSError):
                pass
            finally:
                writer.close()
        deadline = time.monotonic() + 18
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
            if worker.is_alive():
                worker.kill()
                worker.join()


def grpc_service(pipeline_version: str, model_class_path: str) -> None:
    # Get environment variables
    pipeline_version_config = PipelinesConfig.get_version_config(pipeline_version)
    if pipeline_version_config is None:
        logger.error(
            f"No pipeline_version({pipeline_version}) config found in `env.json`."
        )
        return

    ms_config = pipeline_version_config.get("model_service", {})
    grpc_config = ms_config.get("grpc", {})
    multi_processing = grpc_config.get("multi_processing", {})
    disable_omp = multi_processing.get("disable_omp", True)
    # load ml module
    logger.info(f"gRPC load module: {model_class_path}...")
    with thread_config.ml_thread_scope(disable_omp):
        model_class = LoadModule(model_class_path).load_module()
        if model_class is None:
            logger.error("model module instance fail!!!!!!")
            return
        model_instance = model_class()
    logger.info("gRPC load module successfully.")

    # Enable Sentry
    sentry_cog = grpc_config.get("sentry", {})
    sentry_enable = sentry_cog.get("on")
    environment = get_environment()
    logger.info(f"Enable Sentry: {sentry_enable}")
    if sentry_enable:
        sentry_init(
            dsn=sentry_cog.get("dsn"),
            traces_sample_rate=sentry_cog.get("traces_sample_rate"),
            environment=environment,
        )

    # grpc
    is_windows = platform.system().lower() == "windows"
    process_switch = multi_processing.get("on", False)
    port = int(grpc_config.get("port", DEFAULT_GRPC_PORT))
    health_port = isolated_health_port(grpc_config, port)
    service_host = grpc_config.get("service_host", DEFAULT_GRPC_HOST)
    if process_switch and not is_windows:
        # Move PyTorch model weights to shared memory to avoid COW on C++ refcount updates
        inner_model = getattr(model_instance, "model", None)
        if callable(getattr(inner_model, "share_memory", None)):
            inner_model.share_memory()
        # Freeze GC before fork to prevent GC scanning from dirtying shared pages (COW)
        gc.freeze()
        with grpc_features.reserve_port(port) as grpc_port:
            bind_address = f"{service_host}:{grpc_port}"
            sys.stdout.flush()
            # multiprocessing
            workers = []
            process_count = multi_processing.get("process_count", 2)
            if health_port:
                return _supervise(bind_address, model_instance, grpc_config,
                                  process_count, f"{service_host}:{health_port}")
            for _ in range(process_count):
                worker = multiprocessing.Process(
                    target=_run_server,
                    args=(
                        bind_address,
                        model_instance,
                        grpc_config,
                    ),
                )
                worker.start()
                workers.append(worker)
            for worker in workers:
                worker.join()
    else:
        bind_address = f"{service_host}:{port}"
        _run_server(bind_address, model_instance, grpc_config)


if __name__ == "__main__":
    grpc_service(pipeline_version="", model_class_path="")
