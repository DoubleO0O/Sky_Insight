"""Scheduling and bounded disk writes, independent of GTK and live sampling."""

import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from queue import Full as QueueFull

from archive import ArchiveError, Policy, open_file


def default_folder():
    parent = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return parent if parent.is_absolute() else Path.home() / ".local/state"


def explain(error):
    if isinstance(error, ArchiveError):
        return str(error)
    if isinstance(error, (PermissionError, FileNotFoundError)):
        return "无法访问记录位置，请检查目录和权限"
    if isinstance(error, sqlite3.DatabaseError):
        return "记录文件繁忙、损坏或存储不可用。已停止访问，请保留原件。"
    return "记录读写失败。请检查本地目录和可用空间。"


class Recorder:
    def __init__(self, root, policy):
        self.root, self.policy = Path(root), policy
        self.queue = Queue(maxsize=4)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._write, name="sky-archive", daemon=True
        )
        self.paused = False
        self.message = "等待开始"
        self.written = 0
        self.dropped = 0
        self.used = 0
        self.failure = False
        self.previous = None
        self.interruption = False

    @property
    def active(self):
        return self.thread.is_alive() and not self.stop_event.is_set()

    def start(self):
        self.message = "正在检查记录文件…"
        try:
            self.thread.start()
        except (OSError, RuntimeError, MemoryError):
            self.failure = True
            self.message = "无法启动长期记录，请检查可用资源后重试。"
            self.stop_event.set()

    def pause(self, enabled):
        self.paused = enabled
        if enabled:
            self.interruption = True

    def stop(self):
        self.stop_event.set()

    def offer(self, point):
        if not self.active or self.paused:
            return
        if (
            self.previous
            and self.previous.boot == point.boot
            and point.seq > self.previous.seq
        ):
            elapsed = point.elapsed_ms - self.previous.elapsed_ms
            # Permit clock granularity, but never take multiple samples to
            # compensate for a missed interval.
            if 0 <= elapsed < self.policy.period * 1000 - 2:
                self.interruption |= bool(point.gap)
                return
        if self.interruption and not point.gap:
            point = replace(point, gap="长期记录暂停或丢样")
        try:
            self.queue.put_nowait(point)
        except QueueFull:
            self.dropped += 1
            self.interruption = True
        else:
            self.interruption = False
            self.previous = point

    def _write(self):
        try:
            with closing(open_file(self.root, self.policy, create=True)) as archive:
                info = archive.stats()
                self.used = info["bytes"]
                self.message = (
                    "长期记录中 · 旧库不含温度、频率或换入量。请选择新目录记录这些指标。"
                    if getattr(archive, "version", 2) == 1 else "长期记录中"
                )
                while not self.stop_event.is_set() or not self.queue.empty():
                    try:
                        point = self.queue.get(timeout=0.2)
                    except Empty:
                        continue
                    if not self.written and info["count"]:
                        point = replace(point, gap="重新开始长期记录")
                    archive.append(point)
                    self.written += 1
                    self.used = archive.stats()["bytes"]
                self.message = "长期记录已停止"
        except (OSError, ValueError, sqlite3.Error, ArchiveError) as error:
            self.message = explain(error)
            self.failure = True
        finally:
            self.stop_event.set()

    def status(self):
        if self.active and self.paused:
            return "长期记录已暂停"
        if self.thread.is_alive() and self.stop_event.is_set():
            return "正在完成最后的写入…"
        return self.message


def browse(root, *, before=None, after=None):
    with closing(open_file(root, Policy())) as storage:
        return storage.page(before=before, after=after), storage.stats()


def clear(root, proof):
    with closing(open_file(root, Policy(limit=8 * 1024**3), write=True)) as storage:
        storage.clear(proof)
