"""Exercise standalone recovery with synthetic outages, no SDK or hardware."""
import argparse
from contextlib import nullcontext
import gc
import json
import threading
import time
import tracemalloc
from types import SimpleNamespace

from board.edge.service import Link, Monitor
from board.edge.telemetry import Metrics


def run(cycles=10000):
    metrics = Metrics()
    link = Link("synthetic", metrics=metrics)
    output = SimpleNamespace(reconnecting=False, reconnected_at=0, disconnects=0)
    output.is_connected = lambda: not output.reconnecting
    link.output = output
    monitor = Monitor("synthetic", lambda: nullcontext(object()), None,
                      link.send, online=link.connected, metrics=metrics)

    def outage(i):
        stamp = 1000 + 60000 * i
        monitor.command("设防", stamp)
        if monitor.watch is None or monitor.owner is None:
            raise RuntimeError("synthetic arm failed")
        link.receive({"stale": True})
        link._disconnected()
        link.poll(None, monitor, stamp + 1)
        link._reconnected(stamp + 20000)
        link.poll(None, monitor, stamp + 20001)
        if (monitor.fault or monitor.watch is not None or monitor.owner is not None
                or monitor.lease_owner is not None or not link.connected()
                or not link.inbox.empty() or not link.outbox.empty()):
            raise RuntimeError("unexpected state after outage")

    if tracemalloc.is_tracing():
        raise RuntimeError("run in a separate process")
    tracemalloc.start()
    try:
        for i in range(200):
            outage(i)
        gc.collect()
        threads = threading.active_count()
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        started = time.monotonic()
        for i in range(200, cycles + 200):
            outage(i)
        elapsed = time.monotonic() - started
        gc.collect()
        used, peak = tracemalloc.get_traced_memory()
        return dict(synthetic=True, warmup=200, cycles=cycles,
                    elapsed_s=round(elapsed, 3),
                    python_heap_delta_bytes=used-baseline,
                    python_peak_above_baseline_bytes=peak-baseline,
                    thread_delta=threading.active_count()-threads)
    finally:
        tracemalloc.stop()
        monitor.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=10000)
    args = parser.parse_args()
    if not 1 <= args.cycles <= 1000000:
        parser.error("cycles must be between 1 and 1000000")
    print(json.dumps(run(args.cycles)))
