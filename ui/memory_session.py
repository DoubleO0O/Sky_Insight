"""Move the user's opt-in ring across exec without a path, server or on-disk copy."""

import fcntl
import json
import os
import stat
import sys
from pathlib import Path

from archive import MAX_RECORD, ArchiveError, decode, encode
from history import Timeline

INTERVALS = (250, 500, 1000, 2000, 5000, 10000)
MAX_TRANSFER = 48 * 1024 * 1024
SEALS = fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL
ENV = "SKY_INSIGHT_MEMORY_FD"


class SessionError(Exception):
    pass


class MemorySession:
    def __init__(self, line, pins, mode):
        self.line = line
        if line.minutes not in (15, 30, 60) or line.expected_ms not in INTERVALS:
            raise SessionError("内存记录参数不兼容")
        self.pins = set(pins)
        self.mode = mode if mode in ("eco", "off") else "balanced"

    def seal(self):
        pins = [key for key in sorted(self.pins) if self.line.points and key[0] == self.line.points[-1].boot]
        header = json.dumps([1, self.line.minutes, self.line.expected_ms, self.mode, pins]).encode()
        if len(header) > MAX_RECORD or len(pins) > 1024:
            raise SessionError("固定关注项过多，无法切换到后台")
        fd = os.memfd_create("sky-insight-memory", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
        try:
            with os.fdopen(fd, "wb", closefd=False) as out:
                out.write(header + b"\n")
                for point in tuple(self.line.points):
                    data = encode(point)
                    if len(data) > MAX_RECORD or out.tell() + len(data) + 1 > MAX_TRANSFER:
                        raise SessionError("临时记录过大，无法切换模式")
                    # exec discards the only live ring. Reject incompatible data
                    # here while the user can still inspect or export the session.
                    try:
                        decode(data)
                    except ArchiveError as exc:
                        raise SessionError("临时采样无法回读，保留当前会话") from exc
                    out.write(data + b"\n")
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
            os.lseek(fd, 0, os.SEEK_SET)
            return fd
        except BaseException:
            os.close(fd)
            raise

    @classmethod
    def read(cls, fd):
        try:
            meta = os.fstat(fd)
            if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 0 or meta.st_uid != os.geteuid()
                    or not 0 < meta.st_size <= MAX_TRANSFER or fcntl.fcntl(fd, fcntl.F_GET_SEALS) & SEALS != SEALS):
                raise ValueError
            with os.fdopen(fd, "rb", closefd=False) as source:
                source.seek(0)
                version, minutes, interval, mode, pins = json.loads(source.readline(MAX_RECORD + 1))
                if (type(version) is not int or version != 1 or type(minutes) is not int
                        or type(interval) is not int or mode not in ("balanced", "eco", "off")
                        or not isinstance(pins, list) or len(pins) > 1024):
                    raise ValueError
                for boot, pid, start in pins:
                    if (not isinstance(boot, str) or len(boot) > 128 or type(pid) is not int
                            or pid <= 0 or type(start) is not int or start < 0):
                        raise ValueError
                line = Timeline(minutes=minutes)
                line.expected_ms = interval
                result = cls(line, map(tuple, pins), mode)
                for _ in range(line.points.maxlen + 1):
                    data = source.readline(MAX_RECORD + 2)
                    if not data:
                        break
                    if not data.endswith(b"\n"):
                        raise ValueError
                    line.remember(decode(data[:-1]))
                else:
                    raise ValueError
                line.next_gap = "前后台切换，重新建立基线"
                return result
        except (OSError, ValueError, TypeError, RecursionError, ArchiveError) as exc:
            raise SessionError("临时采样记录不完整，无法恢复") from exc


def receive():
    value = os.environ.pop(ENV, None)
    if value is None:
        return None
    if not value.isdecimal() or len(value) > 8 or int(value) < 3:
        raise SessionError("无效的内存记录句柄")
    fd = int(value)
    try:
        return MemorySession.read(fd)
    finally:
        os.close(fd)


def switch(fd, *, background):
    # Only our sealed transfer descriptor survives exec. Never accept a target
    # executable, file path, or command line from the history itself.
    directory = Path(__file__).resolve().parent
    script = directory / ("resident.py" if background else "main.py")
    flags = "-EsB" if directory == Path("/usr/lib/sky-insight") else "-B"
    try:
        os.set_inheritable(fd, True)
        os.execve(sys.executable, [sys.executable, flags, str(script)], {**os.environ, ENV: str(fd)})
    finally:
        os.close(fd)
