"""One cancellable, rate-limited hardware probe shared by all normal views."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, Lock, Thread

INTERVAL = {"eco": 30, "balanced": 10, "full": 3, "off": 20}


def current(last, mode, now):
    if not last or mode != last.get("mode"):
        state = "GPU 监控已关闭" if mode == "off" else "等待读取设备状态"
        return {"mode": mode, "gpu_state": state}
    age = now - last["time"]
    if age < 0 or age > INTERVAL[mode] * 1.6 + 2:
        return {"mode": mode, "time": last["time"], "wall_ms": last.get("wall_ms"),
                "gpu_state": "读数已过期", "stale": True}
    return last


def counter_delta(other, row, field, engine):
    value = row.get(field, {}).get(engine)
    baseline = other.get(field, {}).get(engine)
    if value is None or baseline is None:
        return None
    if value < baseline:
        # Linux DRM allows transient decreases. A return to the previous
        # high water mark must not be charged as new usage.
        row[field][engine] = baseline
        return None
    return value - baseline


def engine_rate(other, row, engine, elapsed):
    capacity = row.get("capacity", {}).get(engine, 1)
    if capacity != other.get("capacity", {}).get(engine, 1) or capacity <= 0:
        return None
    if engine in row["engines"]:
        busy = counter_delta(other, row, "engines", engine)
        basis, scale = "time", elapsed * 1e9
    else:
        busy = counter_delta(other, row, "cycles", engine)
        if engine in row.get("total_cycles", {}):
            if engine in row.get("max_hz", {}) or engine in other.get("max_hz", {}):
                return None
            basis, scale = "cycles", counter_delta(other, row, "total_cycles", engine)
        else:
            maximum = row.get("max_hz", {}).get(engine)
            if not maximum or maximum != other.get("max_hz", {}).get(engine):
                return None
            if engine in other.get("total_cycles", {}):
                return None
            basis, scale = "maxfreq", maximum * elapsed
    if busy is None or not scale or busy > scale * capacity:
        return None
    return basis, busy * 100 / scale


def client_rates(previous, result):
    """Per engine class, one fully occupied engine contributes 100%."""
    elapsed = result["time"] - previous.get("time", result["time"])
    if "monotonic" in result and "monotonic" in previous:
        active = result["monotonic"] - previous["monotonic"]
        if abs(active - elapsed) > 0.1:
            elapsed = 0
        else:
            elapsed = active
    old = {(r["device"], r["client"]): r for r in previous.get("clients", ())}
    for row in result.get("clients", ()):
        row["usage"] = {}
        row["basis"] = {}
        other = old.get((row["device"], row["client"]))
        if not other or elapsed <= 0 or not any(o in other["owners"] for o in row["owners"]):
            continue
        for engine in row["engines"].keys() | row.get("cycles", {}).keys():
            reading = engine_rate(other, row, engine, elapsed)
            if reading is not None:
                row["basis"][engine], row["usage"][engine] = reading


class Probe:
    """No GTK references. A single worker owns and reaps each helper process."""

    def __init__(self, mode="balanced", *, command=None, timeout=2.6, notify=None):
        self.command = command or [sys.executable, "-I", "-B", str(Path(__file__).with_name("hardware.py"))]
        self.timeout = timeout
        self.notify = notify
        self.lock = Lock()
        self.wake = Event()
        self.started = Event()
        self.closed = False
        self.mode = mode
        self.generation = 0
        self.last = {}
        self.sleep_offset = None
        self.child = None
        self.worker = None
        self.retry()

    def retry(self):
        """Retry only on explicit refresh. Hardware must not block process sampling."""
        with self.lock:
            if self.closed or self.worker is not None:
                return
            try:
                worker = Thread(target=self._work, name="sky-hardware", daemon=True)
                worker.start()
            except (OSError, RuntimeError, MemoryError):
                return
            self.worker = worker

    def snapshot(self):
        with self.lock:
            if self.worker is None:
                error = "硬件探测未启动，按 F5 重试"
                state = "GPU 监控已关闭" if self.mode == "off" else error
                return {"mode": self.mode, "gpu_state": state, "error": error}
            now = self._check_clock()
            return current(self.last, self.mode, now)

    def _check_clock(self):
        """Called under the probe lock, including on both sides of a device read."""
        active = time.monotonic()
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        # Bound the difference between the clocks on both sides of the read.
        # Descheduling this thread must not by itself look like a suspend.
        lower, upper = now - time.monotonic(), now - active
        if self.sleep_offset is None or upper < self.sleep_offset:
            self.sleep_offset = upper
        elif lower - self.sleep_offset > 0.25:
            self.sleep_offset = upper
            self.generation += 1
            if self.last:
                self.last = {
                    "mode": self.mode,
                    "time": self.last["time"],
                    "wall_ms": self.last.get("wall_ms"),
                    "gpu_state": "GPU 监控已关闭" if self.mode == "off" else "休眠后重新读取设备状态",
                    "stale": True,
                }
            self.wake.set()
        return now

    def configure(self, mode):
        if mode not in INTERVAL:
            raise ValueError("unknown probe policy")
        with self.lock:
            if mode != self.mode:
                self.mode = mode
                self.generation += 1
                self.last = {}
                self.wake.set()

    def _run(self, mode):
        with subprocess.Popen(
            [*self.command, mode],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            self.child = child
            self.started.set()
            deadline = time.monotonic() + self.timeout
            while True:
                if self.wake.is_set() or time.monotonic() >= deadline:
                    # The unreaped session leader pins this process group. Include
                    # vendor utilities spawned by this helper, never observed tasks.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.communicate()
                    raise TimeoutError
                try:
                    data, _ = child.communicate(timeout=0.12)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if child.returncode or len(data) > 8 * 1024 * 1024:
                raise ValueError("invalid hardware response")
            result = json.loads(data)
            if not isinstance(result, dict) or result.get("mode") != mode or "time" not in result:
                raise ValueError("unexpected hardware protocol")
            return result

    def _work(self):
        while True:
            with self.lock:
                if self.closed:
                    return
                self._check_clock()
                self.wake.clear()
                mode, generation = self.mode, self.generation
                previous = self.last
            started = time.monotonic()
            try:
                result = self._run(mode)
                client_rates(previous, result)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                error = "探测超时" if isinstance(exc, TimeoutError) else "设备读取失败"
                result = {"mode": mode, "time": time.clock_gettime(time.CLOCK_BOOTTIME),
                          "gpu_state": error, "error": error}
            finally:
                self.child = None
            with self.lock:
                self._check_clock()
                if self.closed or generation != self.generation:
                    continue
                self.last = result
            if self.notify:
                self.notify()
            self.wake.wait(max(0.1, started + INTERVAL[mode] - time.monotonic()))

    def close(self):
        with self.lock:
            self.closed = True
            self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=1)
