"""Keep pipe I/O and JSON parsing away from the GTK main loop."""
import json
import os
from pathlib import Path
import subprocess
from threading import Lock, Thread

from gi.repository import GLib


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
        self.child = subprocess.Popen([executable(), "--emergency-stream" if emergency else "--stream"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      bufsize=65536, close_fds=True)
        Thread(target=self.read, name="sky-snapshots", daemon=True).start()

    def send(self, text):
        if not self.closed:
            try:
                self.child.stdin.write(text.encode("ascii") + b"\n")
                self.child.stdin.flush()
            except (BrokenPipeError, OSError):
                self.post({"error": "采集器已断开"})

    def read(self):
        try:
            for line in self.child.stdout:
                if self.closed:
                    break
                frame = json.loads(line)
                if "error" not in frame and frame.get("schema") != 1:
                    self.post({"error": "采集器版本不匹配"})
                    return
                self.post(frame)
        except (ValueError, OSError):
            self.post({"error": "无法读取采样数据"})
        finally:
            if not self.closed:
                self.post({"error": "采集器已停止，请重新启动应用"})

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

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            # Only the child owned by this UI instance, never an observed PID.
            self.child.terminate()
            self.child.wait(timeout=2)
        self.child.stdout.close()
