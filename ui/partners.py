"""Validate optional Sky session data. Desktop navigation never controls a process."""

import os
import re
import time
from collections import Counter
from dataclasses import dataclass

from details import Changed, open_task

INTERFACE = "io.github.DoubleO0O.Sky.Session1"
PATH = "/io/github/DoubleO0O/Sky/Session1"
MAX_ROWS = 512
EXPIRES_MS = 30_000
CHANGED = "会话或所选对象已变化，请刷新后重新选择"
INVALID = "对端返回了无效或过大的数据，已放弃本次读取"
SOURCES = {"system": "系统软件包", "user": "用户安装", "bundle": "随应用提供", "unknown": "来源未知"}
STATES = {
    "active": "已启用",
    "disabled": "已停用",
    "broken": "故障",
    "pending": "待验证",
    "absent": "未安装",
}
TASKS = {
    "decode": "解码",
    "export": "导出",
    "copy": "复制",
    "move": "移动",
    "scan": "扫描",
    "index": "索引",
    "other": "其他任务",
}


class Refused(Exception):
    """A public, local explanation with no untrusted message text."""


@dataclass(frozen=True, slots=True)
class Provider:
    name: str
    read: str
    method: str
    signature: str
    navigate: str | None = None
    action: str | None = None

    @property
    def destination(self):
        return "io.github.DoubleO0O.Sky" + self.name


# Only reviewed providers and typed methods may receive a request.
_PROVIDERS = {
    "mirror": Provider("Mirror", "windows", "ListWindows", "(a(ssuusbut))", "locate", "LocateWindow"),
    "harbor": Provider("Harbor", "tasks", "ListTasks", "(a(ssuttt))"),
    "gallery": Provider("Gallery", "tasks", "ListTasks", "(a(ssuttt))"),
    "modules": Provider("Modules", "modules", "ListModules", "(a(ssss))", "manage", "ShowModule"),
}


def providers():
    return tuple(_PROVIDERS)


def provider(kind):
    if not isinstance(kind, str) or kind not in _PROVIDERS:
        raise Refused("无法识别这个联动服务")
    return _PROVIDERS[kind]


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.+:@-]{0,127}", value)


def natural(value, upper=2**63 - 1):
    return type(value) is int and 0 <= value <= upper


def parse_item(ability, row):
    if not isinstance(row, (list, tuple)) or not row or not identifier(row[0]):
        raise Refused(INVALID)
    if ability == "modules" and len(row) == 4:
        key, version, source, state = row
        if not identifier(version) or source not in SOURCES or state not in STATES:
            raise Refused(INVALID)
        return {"id": key, "version": version, "source": source, "state": state}
    if ability == "windows" and len(row) == 8:
        key, app, workspace, slot, card, visible, pid, start = row
        if (
            not identifier(app)
            or not natural(workspace, 2**32 - 1)
            or not natural(slot, 4)
            or not slot
            or not identifier(card)
            or type(visible) is not bool
        ):
            raise Refused(INVALID)
        extra = {"app": app, "workspace": workspace, "slot": slot, "card": card, "visible": visible}
    elif ability == "tasks" and len(row) == 6:
        key, operation, pid, start, done, total = row
        if operation not in TASKS or not natural(done) or not natural(total) or (total and done > total):
            raise Refused(INVALID)
        extra = {"operation": operation, "done": done, "total": total}
    else:
        raise Refused(INVALID)
    if not natural(pid, 2**31 - 1) or not pid or not natural(start):
        raise Refused(INVALID)
    return {"id": key, "pid": pid, "start": start, **extra}


def parse_items(ability, rows):
    if not isinstance(rows, (list, tuple)) or len(rows) > MAX_ROWS:
        raise Refused(INVALID)
    items = [parse_item(ability, row) for row in rows]
    if len({row["id"] for row in items}) != len(items):
        raise Refused(INVALID)
    return items


def verified_members(items, boot, frame, uid):
    """Count each current local process once, even across hidden windows or cards."""
    if not frame or frame.get("boot") != boot:
        return {}, set()
    counts = Counter((item["pid"], item["start"]) for item in items if "pid" in item)
    members = {}
    for task in frame["processes"]:
        key = task["pid"], task["start"]
        if key in counts and task.get("uid") == uid:
            members[key] = task
    return members, {key for key in members if counts[key] > 1}


def live_member(boot, item):
    try:
        with open_task((boot, item["pid"], item["start"])) as (base, _):
            return base.stat().st_uid == os.geteuid()
    except (OSError, Changed, ValueError):
        return False


def clock_ms():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def recent(selection, session):
    when = selection.get("at_ms")
    if not natural(when) or not 0 <= clock_ms() - when < EXPIRES_MS or selection.get("session") != session:
        raise Refused(CHANGED)


def exchange(peer, kind, selection=None):
    """Read once, or re-read a selected object before a single explicit navigation."""
    spec = provider(kind)
    identity = peer.check()
    boot, guid, owner, device, inode = identity
    version, generation, dev, ino, flags = peer.call("GetCapabilities", None, (), "(usttas)")
    if type(version) is not int or version != 1:
        raise Refused("联动接口版本不兼容，当前仅支持第 1 版")
    if not isinstance(generation, str) or not re.fullmatch("[a-f0-9]{32}", generation):
        raise Refused(INVALID)
    if (device, inode) != (dev, ino):
        raise Refused("对端不在当前 Wayland 会话中")
    if len(flags) > 32 or not all(identifier(flag) for flag in flags):
        raise Refused(INVALID)
    if spec.read not in flags:
        raise Refused("对端尚未提供这项查询，仍可使用本机监控")
    session = [kind, boot, guid, owner, device, inode, generation]
    can_open = bool(spec.action and spec.navigate in flags)
    if selection is not None:
        if not isinstance(selection, dict) or not can_open:
            raise Refused("此服务不支持手动定位")
        recent(selection, session)
    at_ms = clock_ms()
    (raw,) = peer.call(spec.method, "(s)", (generation,), spec.signature)
    items = parse_items(spec.read, raw)
    if peer.check() != identity:
        raise Refused(CHANGED)
    if selection is None:
        return {"session": session, "at_ms": at_ms, "navigate": can_open, "items": items}
    selected = selection.get("item")
    item = next((item for item in items if item == selected), None)
    if item is None or ("pid" in item and not live_member(boot, item)):
        raise Refused(CHANGED)
    recent(selection, session)
    if peer.check() != identity:
        raise Refused(CHANGED)
    # The addressed service must atomically check the generation and never reuse
    # an object token. A timeout after dispatch must not replay this call.
    (opened,) = peer.call(spec.action, "(ss)", (generation, item["id"]), "(b)")
    if opened is not True:
        raise Refused("对端拒绝了定位请求，请刷新后核对")
    return {"opened": True}
