"""Keep pipe I/O and JSON parsing away from the GTK main loop."""

import json
import math
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from threading import Lock, Thread

from gi.repository import GLib


def _count(value):
    # JSON booleans compare equal to 0 and 1 in Python.
    return type(value) is int and 0 <= value < 1 << 64


def _reading(value):
    return (
        value is None
        or _count(value)
        or (type(value) is float and math.isfinite(value) and value >= 0)
    )


def _validate_rows(rows):
    # One scan has only one owner for a given PID. Do not partially update
    # the live table if two records would compete for the same action target.
    if not isinstance(rows, list):
        raise TypeError("invalid process list")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("invalid process row")
        pid = row["pid"]
        if (
            not _count(pid)
            or not pid
            or pid in seen
            or not _count(row["start"])
            or (row["uid"] is not None and not _count(row["uid"]))
            or not isinstance(row["name"], str)
            or not isinstance(row["state"], str)
            or len(row["state"]) != 1
            or not _count(row["parent"])
            or not _count(row["threads"])
            or type(row["nice"]) is not int
            or not _count(row["virtual_bytes"])
            or (row["rss"] is not None and not _count(row["rss"]))
            or not _reading(row["cpu"])
        ):
            raise ValueError("ambiguous or incomplete process row")
        if "scope" in row and not isinstance(row["scope"], str):
            raise TypeError("invalid application scope")
        if "gallery" in row:
            member = row["gallery"]
            if (
                not isinstance(member, dict)
                or not _count(member["pid"])
                or not member["pid"]
                or not _count(member["start"])
                or member["role"] not in ("main", "sandbox", "decoder")
            ):
                raise ValueError("invalid gallery identity")
        rates = row.get("io_rates")
        if rates is not None and (
            not isinstance(rates, dict)
            or not _reading(rates["read"])
            or not _reading(rates["write"])
        ):
            raise ValueError("invalid process I/O")
        seen.add(pid)


def _validate_sample(frame, previous):
    boot, seq, elapsed = frame["boot"], frame["sequence"], frame["elapsed_ms"]
    if (
        not isinstance(boot, str)
        or not boot.strip()
        or not _count(seq)
        or not seq
        or not _count(elapsed)
        or not _count(frame["wall_ms"])
        or not _count(frame["dropped"])
        or not _count(frame["unreadable"])
        or (frame["window_ms"] is not None and not _count(frame["window_ms"]))
        or (frame["window_cores"] is not None and not _count(frame["window_cores"]))
        or not isinstance(frame["cores"], dict)
    ):
        raise ValueError("invalid sample envelope")
    # Validate the local calendar conversion used by the GTK time labels.
    datetime.fromtimestamp(frame["wall_ms"] / 1000).astimezone()
    system = frame["system"]
    if system is not None and (
        not isinstance(system, dict)
        or not all(
            isinstance(system[k], dict) for k in ("disks", "interfaces", "pressure", "errors")
        )
    ):
        raise ValueError("invalid system counters")
    if previous is not None:
        old_boot, old_seq, old_elapsed = previous
        if boot != old_boot or seq <= old_seq or elapsed < old_elapsed:
            raise ValueError("inconsistent sample order")
    cpu, memory = frame["cpu"], frame["memory"]
    if cpu is not None and (not isinstance(cpu, dict) or not _reading(cpu["busy"])):
        raise ValueError("invalid CPU reading")
    if memory is not None and (
        not isinstance(memory, dict)
        or not _count(memory["total"])
        or not memory["total"]
        or any(memory[k] is not None and not _count(memory[k]) for k in ("used", "available"))
    ):
        raise ValueError("invalid memory reading")
    _validate_rows(frame["processes"])
    return boot, seq, elapsed


def boot_ms():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def fresh(sample_ms, period_ms):
    # Include suspend time. Give slow desktops some slack at short intervals.
    return 0 <= boot_ms() - sample_ms <= max(3000, 5 * period_ms // 2)


def executable():
    folder = Path(__file__).resolve().parent
    if folder == Path("/usr/lib/sky-insight"):
        return str(folder / "sky-insight-engine")
    default = folder.parent / "target" / "release" / "sky-insight-engine"
    return os.environ.get("SKY_INSIGHT_ENGINE", str(default))


class Feed:
    def __init__(self, callback, emergency=False):
        self.callback = callback
        self.pending = None
        self.dropped = 0
        self.lock = Lock()
        self.closed = False
        self._reaping = False
        self.started_ms = boot_ms()
        self.child = subprocess.Popen(
            [executable(), "--emergency-stream" if emergency else "--stream"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=65536,
            close_fds=True,
        )
        try:
            os.set_blocking(self.child.stdin.fileno(), False)
            Thread(target=self.read, name="sky-snapshots", daemon=True).start()
        except BaseException:
            # The caller never receives this Feed if initialization fails.
            self.close()
            raise

    def send(self, text):
        if not self.closed:
            try:
                # Each request fits in PIPE_BUF. Never block GTK on a stalled child.
                os.write(self.child.stdin.fileno(), text.encode("ascii") + b"\n")
            except BlockingIOError:
                self.post({"error": "采集器暂时无响应"})
            except (OSError, ValueError):
                self.post({"error": "采集器已断开"})

    def read(self):
        problem = "采集器已停止"
        previous = None
        try:
            for line in self.child.stdout:
                if self.closed:
                    break
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise TypeError("invalid sample")
                if "error" in frame:
                    if not isinstance(frame["error"], str):
                        raise TypeError("invalid sampler error")
                elif type(frame["schema"]) is not int:
                    raise TypeError("invalid schema")
                elif frame["schema"] != 1:
                    problem = "采集器版本不匹配"
                    return
                else:
                    previous = _validate_sample(frame, previous)
                self.post(frame)
        except (KeyError, TypeError, ValueError, OverflowError, OSError, RecursionError):
            problem = "无法读取采样数据"
        finally:
            if not self.closed:
                self.post({"error": problem})

    def post(self, frame):
        with self.lock:
            if self.closed:
                return
            frame["view_backlog"] = int(self.pending is not None)
            if self.pending is None:
                GLib.idle_add(self.deliver)
            else:
                self.dropped += 1
            self.pending = frame

    def deliver(self):
        with self.lock:
            frame, self.pending = self.pending, None
        if not self.closed:
            self.callback(frame)
        return GLib.SOURCE_REMOVE

    def close(self, *, then=None):
        if self.closed:
            return
        self.closed = True
        try:
            self.child.stdin.close()
        except OSError:
            pass
        if then is not None:
            try:
                Thread(target=self.reap, args=(then,), name="sky-reap").start()
                return
            except (RuntimeError, OSError, MemoryError):
                # No worker available. Use the same bounded wait and dispatch
                # the result through GLib, never inline inside close().
                pass
        self.reap(then)

    def reap(self, then=None):
        # A failed start and a worker already entering reap must not both
        # signal the engine or schedule two replacement samplers.
        with self.lock:
            if self._reaping:
                return
            self._reaping = True
        try:
            try:
                self.child.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                # Only this Feed's own child. A stopped engine cannot process TERM.
                self.child.kill()
                self.child.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            # Do not block on the reader's buffered pipe while the child is live.
            reaped = False
        else:
            reaped = True
            try:
                self.child.stdout.close()
            except OSError:
                pass
        if then is not None:
            GLib.idle_add(then, reaped)
