"""One bounded JSON request per controller, without blocking GTK on procfs or NSS."""

import json
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, Thread

from gi.repository import GLib


class Reader:
    def __init__(self, script, timeout=3):
        self.command = [sys.executable, "-I", "-B", str(Path(__file__).with_name(script))]
        self.timeout = timeout
        self.cancel = None

    def stop(self):
        if self.cancel:
            self.cancel.set()
            self.cancel = None

    def read(self, request, done):
        self.read_task(lambda token: self.run(token, request), done)

    def read_task(self, work, done):
        """Replace a pending request, including a bounded local read with its own protocol."""
        self.stop()
        token = Event()
        self.cancel = token

        def worker():
            try:
                result = work(token)
            except (OSError, RuntimeError, MemoryError):
                result = {"error": "任务未能完成，请重新核对当前状态"}
            GLib.idle_add(self.deliver, token, done, result)

        try:
            Thread(target=worker, name="sky-lookup", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            # Even a failed start must respect cancellation and replacement.
            GLib.idle_add(self.deliver, token, done, {"error": "未能启动操作，请检查可用资源。"})

    def run(self, token, request):
        try:
            with subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            ) as child:
                deadline = time.monotonic() + self.timeout
                data = json.dumps(request, ensure_ascii=True).encode("ascii")
                while True:
                    if token.is_set() or time.monotonic() > deadline:
                        child.kill()
                        child.communicate()
                        raise TimeoutError
                    try:
                        output, _ = child.communicate(data, timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        data = None
                if child.returncode or len(output) > 12 * 1024 * 1024:
                    raise ValueError("unreadable reply")
                result = json.loads(output)
                if not isinstance(result, dict):
                    raise TypeError("invalid reply")
        except TimeoutError:
            result = {"error": "读取超时，其他监控仍在运行"}
        except (OSError, ValueError, TypeError, RuntimeError, MemoryError, RecursionError):
            result = {"error": "暂时无法读取，其他监控仍在运行"}
        return result

    def deliver(self, token, done, result):
        if token is self.cancel and not token.is_set():
            self.cancel = None
            done(result)
        return GLib.SOURCE_REMOVE
