"""Explicit, bounded loopback-only connection burst experiment."""
from __future__ import annotations

import socket
import threading
import time


def run_loopback_burst(connections: int = 30) -> dict:
    if type(connections) is not int or not 1 <= connections <= 100:
        raise ValueError("connections must be between 1 and 100")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    accepted = 0
    lock = threading.Lock()
    ready = threading.Event()
    stop = threading.Event()

    def accept_loop():
        nonlocal accepted
        server.settimeout(0.5)
        while not stop.is_set() and accepted < connections:
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with lock:
                accepted += 1
            client.close()

    try:
        server.bind(("127.0.0.1", 0))
        server.listen(connections)
        port = server.getsockname()[1]
        worker = threading.Thread(target=accept_loop, daemon=True)
        worker.start()
        ready.set()
        started = time.monotonic()
        for _ in range(connections):
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
        worker.join(timeout=2.0)
        elapsed = time.monotonic() - started
        stop.set()
    finally:
        server.close()
    return {
        "kind": "loopback_connection_burst",
        "synthetic": True,
        "connections": accepted,
        "window_s": round(elapsed, 3),
        "source_count": 1 if accepted else 0,
        "bind_scope": "loopback_only",
        "server_closed": server.fileno() == -1,
    }
