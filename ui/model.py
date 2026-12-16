"""Pure presentation state. No process management is keyed by a view index."""
from collections import deque
from datetime import datetime
import math

STATES = {
    "R": "运行", "S": "睡眠", "D": "等待 I/O", "T": "已暂停",
    "t": "跟踪停止", "Z": "僵尸", "X": "已退出", "I": "空闲",
    "P": "已停放", "x": "已退出", "W": "等待",
}
SORTS = ("cpu", "rss", "pid", "name", "threads", "start")


def identity(frame, task):
    return frame["boot"], task["pid"], task["start"]


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")


def percent(value):
    return "—" if value is None or not math.isfinite(value) else f"{value:.1f}%"


def size(value, binary=True):
    if value is None:
        return "—"
    step = 1024 if binary else 1000
    units = ("B", "KiB", "MiB", "GiB", "TiB") if binary else ("B", "kB", "MB", "GB", "TB")
    for unit in units[:-1]:
        if value < step:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= step
    return f"{value:.1f} {units[-1]}"


def item_cpu(item, cores, normalized):
    value = item["cpu"]
    if value is None or not normalized:
        return value
    return value / cores if cores else None


def sort_key(item, field, descending):
    value = item.get(field)
    missing = value is None
    if isinstance(value, str):
        value = value.casefold()
    elif not missing and descending:
        value = -value
    return missing, value, item["pid"]


class ProcessTable:
    """Frozen paint, order lock, pinning and selection are independent."""

    def __init__(self):
        self.frame = None
        self.latest = None
        self.live = {}
        self.rows = []
        self.order = []
        self.selected = None
        self.locked = None
        self.pins = set()
        self.frozen = False
        self.hold_order = False
        self.query = ""
        self.sort = "cpu"
        self.descending = True
        self.normalized = False
        self.binary = True
        self._retired = {}
        self.trace = deque(maxlen=60)
        self._step_after = None

    def accept(self, frame):
        self.latest = frame
        if self.frozen and (self._step_after is None or frame["sequence"] <= self._step_after):
            return False
        self._step_after = None
        self._show(frame)
        return True

    def _show(self, frame):
        if self.frame and self.frame["boot"] != frame["boot"]:
            self.pins.clear()
            self.order.clear()
            self._retired.clear()
            self.trace.clear()
            self.selected = self.locked = None
        before, self.frame = self.live, frame
        self.live = {identity(frame, p): p for p in frame["processes"]}
        for key in self.order:
            if key not in self.live and key in before:
                if self.hold_order or self.locked == key or key == self.selected or key in self.pins:
                    self._retired[key] = {**before[key], "exited": True, "cpu": None}
        self._retired = {k: v for k, v in self._retired.items() if k not in self.live}
        cpu, mem = frame.get("cpu"), frame.get("memory")
        used = mem and mem["used"]
        self.trace.append((cpu and cpu["busy"], 100 * used / mem["total"] if used is not None else None))
        self.rebuild()

    def freeze(self, enabled):
        self.frozen = enabled
        self._step_after = None
        if not enabled and self.latest is not None and self.latest is not self.frame:
            self._show(self.latest)

    def request_step(self):
        if self.frozen and self.latest:
            self._step_after = self.latest["sequence"]

    def matches(self, row):
        query = self.query.strip().casefold()
        return not query or query in row["name"].casefold() or query in str(row["pid"])

    def rebuild(self):
        if not self.hold_order:
            self._retired = {k: v for k, v in self._retired.items()
                             if k == self.locked or k == self.selected or k in self.pins}
        records = {**self._retired, **self.live}
        visible = {k: v for k, v in records.items() if self.matches(v)}
        sorted_keys = sorted(visible, key=lambda k: sort_key(visible[k], self.sort, self.descending))
        if self.hold_order:
            old = [k for k in self.order if k in visible]
            retained = set(old)
            order = old + [k for k in sorted_keys if k not in retained]
        else:
            order = sorted(sorted_keys, key=lambda k: k not in self.pins)
            if self.locked in visible and self.locked in self.order:
                anchor = self.order.index(self.locked)
                order.remove(self.locked)
                order.insert(min(anchor, len(order)), self.locked)
        self.order = order
        self.rows = [visible[k] for k in order]

    def select(self, index):
        if index is None or not 0 <= index < len(self.order):
            self.selected = None
        else:
            self.selected = self.order[index]
        if self.locked and self.locked != self.selected:
            self.locked = None

    def toggle_pin(self):
        if self.selected:
            self.pins.symmetric_difference_update({self.selected})
            self.rebuild()

    def toggle_lock(self):
        self.locked = None if self.locked else self.selected

    def selection(self):
        return self.live.get(self.selected) or self._retired.get(self.selected)

    def fields(self, i):
        row, key = self.rows[i], self.order[i]
        state = "已退出" if row.get("exited") else STATES.get(row["state"], row["state"])
        prefix = ("★  " if key in self.pins else "") + ("◆  " if key == self.locked else "")
        return (prefix + row["name"], str(row["pid"]), state,
                percent(item_cpu(row, len(self.frame["cores"]), self.normalized)),
                size(row["rss"], self.binary), str(row["threads"]),
                str(row["uid"]) if row["uid"] is not None else "—",
                str(row["parent"]), str(row["nice"]), size(row["virtual_bytes"], self.binary))
