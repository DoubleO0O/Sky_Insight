"""Fail-closed, single-process Linux actions. No numeric-PID signal fallback."""

import os
import select
import signal
import time
from dataclasses import dataclass
from pathlib import Path

ACTIONS = {
    "interrupt": ("请求退出", signal.SIGINT, "发送 SIGINT。程序可处理或忽略请求，也可能立即退出。"),
    "terminate": ("终止进程", signal.SIGTERM, "发送 SIGTERM。程序可能来不及保存文档。"),
    "kill": ("强制结束", signal.SIGKILL, "发送 SIGKILL，程序无法清理或保存数据。"),
    "pause": ("暂停进程", signal.SIGSTOP, "进程会停住，并可能继续持有锁和设备。"),
    "resume": ("继续进程", signal.SIGCONT, "恢复执行已暂停的进程。"),
}


class Refused(Exception):
    """A condition prevents proving the target is still safe to operate on."""


class Confirmed(str):
    """An observed result that allows a deferred window close to proceed."""


@dataclass(frozen=True)
class Target:
    boot: str
    pid: int
    start: int
    uid: int
    name: str

    @classmethod
    def from_row(cls, frame, row):
        if not row or row.get("exited") or row["uid"] is None:
            raise Refused("目标已退出或所有者未知")
        return cls(frame["boot"], row["pid"], row["start"], row["uid"], row["name"])


def read_identity(pid):
    path = Path("/proc") / str(pid)
    stat = (path / "stat").read_bytes()
    name, fields = stat.rsplit(b") ", 1)
    values = fields.split()
    if len(values) < 20 or not name.startswith(f"{pid} (".encode()):
        raise Refused("内核进程记录不完整")
    uids = next(line for line in (path / "status").read_bytes().splitlines() if line.startswith(b"Uid:"))
    ids = tuple(int(uid) for uid in uids.split()[1:])
    if len(ids) != 4 or len(set(ids)) != 1:
        raise Refused("目标有不同的实际或有效用户，拒绝操作")
    command = name.split(b" (", 1)[1].decode("utf-8", errors="replace")
    return (int(values[19]), ids[0], command, values[0].decode("ascii"), int(values[1]))


def own_ancestors():
    pid = os.getpid()
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        pid = int(fields[1])
    return seen


def exited(fd, wait_ms=0):
    poll = select.poll()
    poll.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    events = poll.poll(wait_ms)
    if any(flags & (select.POLLERR | select.POLLNVAL) for _, flags in events):
        raise Refused("无法核对进程句柄状态")
    return any(flags & (select.POLLIN | select.POLLHUP) for _, flags in events)


def confirmation_time():
    # A suspended laptop must not give an old confirmation a new lease on wake.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def check_deadline(created):
    if not 0 <= confirmation_time() - created <= 30:
        raise Refused("确认已过期，请重新选择")


def fd_pid(info):
    # The kernel renders Pid in the namespace of this procfs mount. An
    # invisible task has Pid 0 and a reaped task has Pid -1.
    values = [line[4:].strip() for line in info.splitlines() if line.startswith("Pid:")]
    if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
        raise Refused("无法验证进程句柄")
    if len(values[0]) > 10 or not 0 < int(values[0]) <= 2**31 - 1:
        raise Refused("进程句柄已失效或在当前列表中不可见")
    return int(values[0])


def verify_instance(target, fd, created):
    if fd is None or exited(fd):
        raise Refused("进程已退出或操作已取消")
    check_deadline(created)
    if fd_pid(Path(f"/proc/self/fdinfo/{fd}").read_text()) != target.pid:
        raise Refused("进程句柄与列表中的实例不一致，未执行")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    start, uid, name, state, _ = read_identity(target.pid)
    if (boot, start, uid, name) != (target.boot, target.start, target.uid, target.name):
        raise Refused("进程身份发生变化，未执行")
    if uid != os.geteuid() or uid == 0 or state in ("Z", "X", "x") or exited(fd):
        raise Refused("目标已退出或权限发生变化")
    signal.pidfd_send_signal(fd, 0)
    return state


class Pinned:
    """Own one pidfd from before the confirmation until cancel or completion."""

    def __init__(self, target, protected=()):
        self.fd = None
        self.target = target
        self.created = confirmation_time()
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise Refused("系统缺少安全的进程句柄，已禁用操作")
        if target.pid <= 1 or target.pid in protected or target.pid in (os.getpid(), os.getppid()):
            raise Refused("系统或监控进程受保护")
        if target.uid != os.geteuid() or os.geteuid() == 0:
            raise Refused("只允许普通用户操作自己的进程")
        if os.readlink("/proc/self") != str(os.getpid()):
            raise Refused("进程列表与当前 PID 编号空间不一致，只能查看")
        try:
            if target.pid in own_ancestors():
                raise Refused("启动本程序的进程受保护")
            self.fd = os.pidfd_open(target.pid)
            self.check()
        except BaseException:
            self.close()
            raise

    def check(self):
        return verify_instance(self.target, self.fd, self.created)

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                os.close(fd)
            except OSError:
                # Linux releases the descriptor before reporting a close error.
                # Retrying a reused number could close an unrelated descriptor.
                pass


class PendingAction(Pinned):
    def __init__(self, target, action, protected=()):
        if action not in ACTIONS:
            raise Refused("不支持此操作")
        self.action = action
        super().__init__(target, protected)

    def check(self):
        state = super().check()
        if self.action == "resume" and state != "T":
            raise Refused("进程当前不处于可继续的暂停状态")
        if self.action == "pause" and state in ("T", "t"):
            raise Refused("目标已暂停或正在被调试")
        return state

    def confirm(self):
        try:
            self.check()
            check_deadline(self.created)
            signal.pidfd_send_signal(self.fd, ACTIONS[self.action][1])
            try:
                return self.observe()
            except Exception:  # noqa: BLE001 - the signal has already left the process.
                return self.unconfirmed()
        finally:
            self.close()

    def observe(self):
        deadline = time.monotonic() + 0.75
        while time.monotonic() < deadline:
            if exited(self.fd, 30):
                if self.action in ("pause", "resume"):
                    return "已发送信号，但目标已退出，无法核对暂停或继续状态。"
                return Confirmed("已确认目标进程退出")
            start, uid, name, state, _ = read_identity(self.target.pid)
            if start != self.target.start:
                return "已发送信号，原目标已退出，PID 已复用。请核对原目标，避免重复操作。"
            if (uid, name) != (self.target.uid, self.target.name):
                return self.unconfirmed()
            if self.action == "pause" and state == "T":
                return Confirmed("已确认进程暂停")
            if self.action == "resume" and state in ("R", "S", "D", "I"):
                return Confirmed("已确认进程继续运行")
        return self.unconfirmed()

    def unconfirmed(self):
        return f"已发送 {ACTIONS[self.action][1].name}，尚未确认目标状态。请刷新核对，避免重复操作。"


def reason(exc):
    if isinstance(exc, Refused):
        return str(exc)
    if isinstance(exc, PermissionError):
        return "权限不足，未执行操作"
    if isinstance(exc, (ProcessLookupError, FileNotFoundError)):
        return "进程已退出或在当前会话中不可见"
    return "无法安全核验目标，请刷新后重试"
