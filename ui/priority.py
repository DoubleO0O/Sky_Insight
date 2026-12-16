"""Manual nice changes with a kernel-held numeric PID reservation.

Linux setpriority(PRIO_PROCESS) accepts only a number. A pidfd alone does
not reserve that number after the task is reaped. A short-lived helper can
reserve a group leader's PID by joining that existing POSIX process group.
Linux keeps the ID allocated for as long as a PGID member exists. The
helper itself holds the reservation during the one PRIO_PROCESS call.
There is no fallback to an unreserved PID or group-wide operation.
"""

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from actions import (
    Pinned,
    Refused,
    Target,
    check_deadline,
    exited,
    own_ancestors,
    reason,
    verify_instance,
)


def validate(old, value):
    if any(type(n) is not int or not -20 <= n <= 19 for n in (old, value)):
        raise Refused("Nice 必须是 −20 到 19 的整数")
    if old == value:
        raise Refused("Nice 与原值相同，未修改")


def check_scope(target, old):
    pid = target.pid
    if os.getsid(pid) != os.getsid(0) or os.getpgid(pid) != pid:
        raise Refused("仅支持同一 POSIX 会话的进程组组长。此实例无法安全锁定数字 PID。")
    if os.sched_getscheduler(pid) not in (os.SCHED_OTHER, os.SCHED_BATCH):
        raise Refused("不调整实时、空闲或专用调度策略的进程")
    if os.getpriority(os.PRIO_PROCESS, pid) != old:
        raise Refused("Nice 已发生变化，请刷新后重新确认")


def fd_pid(info):
    values = [line.split(":", 1)[1].strip() for line in info.splitlines() if line.startswith("Pid:")]
    if len(values) != 1 or not values[0].isdecimal() or int(values[0]) <= 0:
        raise Refused("无法验证进程句柄")
    return int(values[0])


def verify_request(target, old, value, fd, created):
    validate(old, value)
    if target.pid <= 1 or target.pid in own_ancestors() or os.geteuid() == 0:
        raise Refused("系统或监控进程受保护")
    if fd_pid(Path(f"/proc/self/fdinfo/{fd}").read_text()) != target.pid:
        raise Refused("进程句柄与目标不一致")
    if verify_instance(target, fd, created) not in ("R", "S"):
        raise Refused("仅支持运行或可中断睡眠中的进程")
    check_scope(target, old)


def apply_nice(target, old, value, fd, created):
    if os.getpgrp() != target.pid:
        raise Refused("未锁定进程编号")
    check_deadline(created)
    verify_request(target, old, value, fd, created)
    if exited(fd) or os.getpgrp() != target.pid:
        raise Refused("目标已退出，未调整优先级")
    # The caller is itself the PGID holder. Even if the selected task is
    # reaped at this instant, nobody can recycle that PID during this call.
    check_deadline(created)
    os.setpriority(os.PRIO_PROCESS, target.pid, value)
    try:
        actual = os.getpriority(os.PRIO_PROCESS, target.pid)
        verify_instance(target, fd, created)
    except (OSError, ValueError, Refused, StopIteration):
        return "已提交调整，目标退出或无法回读，请刷新核对"
    if actual != value:
        return f"请求 Nice {value}，当前回读为 {actual}，请检查其他调度设置"
    return f"已确认 PID {target.pid} 主线程 Nice 从 {old} 变为 {actual}"


class PendingNice(Pinned):
    def __init__(self, target, old, value, protected=()):
        validate(old, value)
        self.old, self.value = old, value
        super().__init__(target, protected)

    def check(self):
        state = super().check()
        if state not in ("R", "S"):
            raise Refused("仅支持运行或可中断睡眠中的进程")
        check_scope(self.target, self.old)
        return state

    def confirm(self):
        try:
            self.check()
            request = [asdict(self.target), self.old, self.value, self.fd, self.created]
            try:
                result = subprocess.run(
                    [sys.executable, "-IB", str(Path(__file__).resolve())],
                    input=json.dumps(request).encode(), pass_fds=(self.fd,), capture_output=True, timeout=3,
                )
            except subprocess.TimeoutExpired:
                return "优先级调整未及时返回，请先刷新核对结果"
            if result.returncode or not 0 < len(result.stdout) < 1024:
                return "未收到优先级调整结果，请先刷新核对"
            return result.stdout.decode("utf-8").strip()
        finally:
            self.close()


def run():
    try:
        fields, old, value, fd, created = json.loads(sys.stdin.buffer.read(4096))
        target = Target(**fields)
        verify_request(target, old, value, fd, created)
        # Never move the selected process. Only this one-off helper joins
        # the group, after approval and before rechecking the original pidfd.
        if os.getpgrp() != target.pid:
            os.setpgid(0, target.pid)
        return apply_nice(target, old, value, fd, created)
    except (OSError, Refused, ValueError, TypeError, IndexError, StopIteration) as exc:
        return reason(exc)


if __name__ == "__main__":
    print(run())
