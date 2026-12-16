"""Keep pipe I/O and JSON parsing away from the GTK main loop."""
import json
import os
from pathlib import Path
import subprocess
from threading import Lock, Thread
import time

from gi.repository import GLib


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
        self.started_ms = boot_ms()
        self.child = subprocess.Popen([executable(), "--emergency-stream" if emergency else "--stream"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      bufsize=65536, close_fds=True)
        os.set_blocking(self.child.stdin.fileno(), False)
        Thread(target=self.read, name="sky-snapshots", daemon=True).start()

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
        try:
            for line in self.child.stdout:
                if self.closed:
                    break
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise ValueError("invalid sample")
                if "error" not in frame and frame.get("schema") != 1:
                    problem = "采集器版本不匹配"
                    return
                self.post(frame)
        except (ValueError, OSError):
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
        if then:
            Thread(target=self.reap, args=(then,), name="sky-reap").start()
        else:
            self.reap()

    def reap(self, then=None):
        try:
            self.child.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            # Only this Feed's own child. A stopped engine cannot process TERM.
            self.child.kill()
            try:
                self.child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if then:
                    GLib.idle_add(then, False)
                return
        self.child.stdout.close()
        if then:
            GLib.idle_add(then, True)
