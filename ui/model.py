"""Pure presentation state. No process management is keyed by a view index."""
import math
from collections import deque
from datetime import datetime
from heapq import nsmallest
from itertools import chain

from groups import application_key, display_name, task_name

STATES = {
    "R": "运行", "S": "睡眠", "D": "等待 I/O", "T": "已暂停",
    "t": "跟踪停止", "Z": "僵尸", "X": "已退出", "I": "空闲",
    "P": "已停放", "x": "已退出", "W": "等待",
}
SORTS = ("cpu", "rss", "pid", "name", "threads", "start")
# Pausing order must not turn short-lived tasks into an unbounded second history.
RETIRED_LIMIT = 1024


def identity(frame, task):
    return frame["boot"], task["pid"], task["start"]


def retired_row(task):
    # Keep the identity and labels needed to find a departed task. Neither the
    # last live state nor its resource readings belong in a current ranking.
    return {
        **{k: task[k] for k in ("pid", "start", "uid", "name", "scope", "gallery") if k in task},
        "exited": True,
        "state": "X",
        "parent": None,
        "cpu": None,
        "rss": None,
        "threads": None,
    }


def disk_problem(system):
    problem = system.get("errors", {}).get("/proc/diskstats")
    if problem:
        return problem
    for disk in system.get("disks", {}).values():
        if disk.get("layer") not in ("device", "partition", "mapped", "virtual"):
            return "UnknownLayer"
    return None


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")


def sample_time(ms):
    """Show each endpoint's own local date, including subsecond samples."""
    seconds, fraction = divmod(ms, 1000)
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S") + f".{fraction:03d}"


def percent(value):
    return "—" if value is None or not math.isfinite(value) else f"{value:.1f}%"


def cpu_warning(observed, expected):
    if observed is None or expected is None:
        return ""
    return f"CPU 计时异常，实测 {observed}，预计 {expected:.1f} ticks"


def cpu_caption(frame):
    cpu = frame.get("cpu") or {}
    if cpu.get("busy") is None:
        if cpu.get("expected_ticks") is not None:
            return "CPU 计时异常，本次读数已略过"
        if frame.get("suspended_ms"):
            return "休眠后重新建立基线"
        if frame.get("window_ms") is not None and frame.get("window_cores", 0) is None:
            return "逻辑 CPU 已变化，正在重新建立基线"
        return "等待下一次有效采样" if frame.get("window_ms") is not None else "正在建立基线"
    return f"{len(frame['cores'])} 逻辑 CPU  ·  I/O 等待 {percent(cpu.get('iowait'))}"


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
    value = task_name(item) if field == "name" else item.get(field)
    missing = value is None
    if isinstance(value, str):
        value = value.casefold()
    elif not missing and descending:
        value = -value
    return missing, value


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
        self.view = "tasks"
        self.collapsed = set()
        self.sort = "cpu"
        self.descending = True
        self.normalized = False
        self.binary = True
        self._retired = {}
        self.retired_pruned = 0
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
        if self.frame and (self.frame.get("sequence", 0) + 1 != frame.get("sequence")
                           or frame.get("suspended_ms") or frame.get("gap")):
            self.trace.append((None, None))
        if self.frame and self.frame["boot"] != frame["boot"]:
            self.pins.clear()
            self.order.clear()
            self._retired.clear()
            self.retired_pruned = 0
            self.trace.clear()
            self.collapsed.clear()
            self.selected = self.locked = None
        before, self.frame = self.live, frame
        self.live = {identity(frame, p): p for p in frame["processes"]}
        # A filter or collapsed group can hide a pinned or selected process.
        # Preserve its departure even when it has no visible row this frame.
        tracked = self.pins | {self.selected, self.locked}
        for key in chain(self.order if self.hold_order else (), tracked):
            if key in before and key not in self.live and key not in self._retired:
                self._retired[key] = retired_row(before[key])
        if self._retired:
            self._retired = {k: v for k, v in self._retired.items() if k not in self.live}
        cpu, mem = frame.get("cpu"), frame.get("memory")
        used = mem and mem["used"]
        self.trace.append((cpu and cpu["busy"], 100 * used / mem["total"] if used is not None else None))
        self.rebuild(sampled=True)

    def freeze(self, enabled):
        self.frozen = enabled
        self._step_after = None
        if not enabled and self.latest is not None and self.latest is not self.frame:
            self._show(self.latest)

    def request_step(self, *, restarting=False):
        if self.frozen and self.latest:
            self._step_after = 0 if restarting else self.latest["sequence"]

    def matches(self, row):
        query = self.query.strip()
        if not query:
            return True
        group = application_key(row)
        application = display_name(group).casefold() if group else ""
        for token in query.split():
            word = token.casefold()
            if word.startswith("uid:"):
                if word[4:] != str(row["uid"]):
                    return False
            elif word.startswith("state:"):
                # Linux distinguishes a signal stop (T) from a tracing stop (t).
                code = row["state"]
                if code in ("T", "t") and word[6:] == "t":
                    if token[6:] != code:
                        return False
                elif word[6:] not in (code.casefold(), STATES.get(code, "").casefold()):
                    return False
            elif word.startswith("pid:"):
                if word[4:] != str(row["pid"]):
                    return False
            elif (word not in row["name"].casefold() and word not in str(row["pid"])
                  and word not in application and word not in task_name(row).casefold()):
                return False
        return True

    def set_view(self, view):
        if view not in ("tasks", "tree", "apps"):
            raise ValueError("unknown process view")
        self.view = view
        self.order.clear()
        self.collapsed.clear()
        if self.selected and self.selected[1] == "app":
            self.selected = None
        self.rebuild()

    def expand_or_collapse(self, index):
        if not 0 <= index < len(self.rows):
            return False
        row = self.rows[index]
        if not (row.get("group") or row.get("expandable")):
            return False
        self.collapsed.symmetric_difference_update({self.order[index]})
        self.rebuild()
        return True

    def trim_retired(self):
        if not self.hold_order:
            self.retired_pruned = 0
        if not self._retired or (self.hold_order and len(self._retired) <= RETIRED_LIMIT):
            return False
        protected = self.pins | {self.selected, self.locked}
        if not self.hold_order:
            self._retired = {k: v for k, v in self._retired.items() if k in protected}
            return False
        expired = [k for k in self._retired if k not in protected]
        remove = expired[:-RETIRED_LIMIT]
        for key in remove:
            del self._retired[key]
        self.retired_pruned += len(remove)
        return bool(remove)

    def rebuild(self, *, sampled=False):
        pruned = self.trim_retired()
        records = {**self._retired, **self.live}
        visible = {k: v for k, v in records.items() if self.matches(v)}

        def rank(row):
            return sort_key(row, self.sort, self.descending)

        sorted_keys = sorted(visible, key=lambda k: (rank(visible[k]), visible[k]["pid"]))
        sorted_keys.sort(key=lambda k: k not in self.pins)
        if self.view != "tasks":
            from groups import application_rows, tree_rows
            if self.view == "apps":
                header_rank = rank if self.sort in ("cpu", "threads", "name") else None
                rendered = application_rows(visible, sorted_keys, self.collapsed, rank=header_rank, pins=self.pins)
            else:
                rendered = tree_rows(visible, sorted_keys, self.collapsed)
            visible = dict(rendered)
            sorted_keys = list(visible)
            if not self.query:
                active_apps = {(k[0], "app", p["uid"], group) for k, p in self.live.items()
                               if (group := application_key(p))}
                self.collapsed.intersection_update(self.live.keys() | active_apps)
        if self.hold_order:
            old = [k for k in self.order if k in visible]
            retained = set(old)
            order = old + [k for k in sorted_keys if k not in retained]
            if (sampled or pruned) and len(old) < len(self.order) and self.selected in retained:
                # A group header or a state-filtered row can disappear even
                # while its process is retained. Keep the selection in place
                # on refresh without undoing a user's filter or collapse.
                anchor = self.order.index(self.selected)
                order.remove(self.selected)
                order.insert(min(anchor, len(order)), self.selected)
        else:
            order = sorted_keys
            if self.locked in visible and self.locked in self.order:
                anchor = self.order.index(self.locked)
                order.remove(self.locked)
                order.insert(min(anchor, len(order)), self.locked)
        self.order = order
        self.rows = [visible[k] for k in order]
        if self.view != "tasks" and (self.hold_order or self.locked):
            from groups import show_displaced_parents

            show_displaced_parents(self.rows, self.view)

    def select(self, index):
        if index is None or not 0 <= index < len(self.order):
            self.selected = None
        else:
            self.selected = self.order[index]
        if self.locked and self.locked != self.selected:
            self.locked = None

    def toggle_pin(self):
        if self.selected in self.pins or self.selected in self.live:
            self.pins.symmetric_difference_update({self.selected})
            self.rebuild()

    def toggle_lock(self):
        if self.locked:
            self.locked = None
        elif self.selected in self.live:
            self.locked = self.selected

    def selection(self):
        return self.live.get(self.selected) or self._retired.get(self.selected)

    def latest_processes(self):
        """Return the last sampled identities, independently of frozen rows."""
        if self.latest is None:
            return {}
        if self.latest is self.frame:
            return self.live
        return {identity(self.latest, p): p for p in self.latest["processes"]}

    def leaders(self, metric, *, held=None):
        """Rank the latest sample, preserving instances during a press or keyboard focus."""
        frame = self.latest
        if not frame:
            return []
        cores = frame.get("window_cores")

        def reading(p):
            if p is None:
                return None
            return item_cpu(p, cores, self.normalized) if metric == "cpu" else p[metric]

        if held is not None:
            live = self.latest_processes()
            return [(key, live.get(key), reading(live.get(key))) for key in held]
        if metric == "cpu" and self.normalized and not cores:
            return []
        top = nsmallest(5, (p for p in frame["processes"] if p[metric] is not None),
                        key=lambda p: (-p[metric], p["pid"]))
        return [(identity(frame, p), p, reading(p)) for p in top]

    def fields(self, i):
        row, key = self.rows[i], self.order[i]
        cpu = percent(item_cpu(row, self.frame.get("window_cores"), self.normalized))
        if row.get("group"):
            mark = "▸  " if key in self.collapsed else "▾  "
            return (mark + row["name"], "—", f"{row['members']} 个进程",
                    cpu,
                    "不合计 RSS", str(row["threads"]), str(row["uid"]), "—", "—", "—")
        state = "已退出" if row.get("exited") else STATES.get(row["state"], row["state"])
        prefix = ("★  " if key in self.pins else "") + ("◆  " if key == self.locked else "")
        name = task_name(row)
        if self.view != "tasks":
            prefix = "    " * min(8, row.get("depth", 0)) + prefix
            if hint := row.get("parent_hint"):
                name += "  ·  " + hint
                prefix += "↪  "
            if row.get("expandable"):
                prefix += "▸  " if key in self.collapsed else "▾  "
            elif row.get("unattributed") and not row.get("exited"):
                prefix += "归属未知 · "
            elif row.get("depth"):
                prefix += "└  "
        uid = str(row["uid"]) if row["uid"] is not None else "—"
        if row.get("exited"):
            return (prefix + name, str(row["pid"]), state, "—", "—", "—", uid, "—", "—", "—")
        return (prefix + name, str(row["pid"]), state,
                cpu,
                size(row["rss"], self.binary), str(row["threads"]),
                uid,
                str(row["parent"]), str(row["nice"]), size(row["virtual_bytes"], self.binary))
