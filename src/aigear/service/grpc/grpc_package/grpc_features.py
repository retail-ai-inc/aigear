from threading import Event
import signal
from contextlib import contextmanager
from typing import Any
import socket


def wait_until_closed(server: Any) -> None:
    """
    Wait indefinitely until receiving a signal to shut down the service.
    """

    shutdown = Event()

    def sigterm_handler(signum, frame):
        shutdown.set()

    previous = signal.signal(signal.SIGTERM, sigterm_handler)
    try:
        shutdown.wait()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        server.stop(grace=15).wait(timeout=16)


@contextmanager
def reserve_port(port: int):
    """
    Find and reserve a port for all subprocesses to use
    """
    if socket.has_ipv6:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    else:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        if sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) == 0:
            raise RuntimeError("Failed to set SO_REUSEPORT.")
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", port))
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()
