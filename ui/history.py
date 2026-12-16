"""Bounded, local sampling history. Every point is immutable and read-only."""
from collections import deque
from dataclasses import dataclass, replace
from heapq import nlargest
from hashlib import blake2s
from math import ceil
from sys import getsizeof

from groups import application_key, display_name, task_name
from model import identity, percent, size

TOP = 5
PARTNER_LIMIT = 16
METRICS = {
    "cpu": ("CPU 忙碌", "%"),
    "memory": ("内存占用", "%"),
    "disk_read": ("磁盘读取", "B/s"),
    "disk_write": ("磁盘写入", "B/s"),
    "net_down": ("网络接收", "B/s"),
    "net_up": ("网络发送", "B/s"),
    "cpu_psi": ("CPU 等待", "%"),
    "mem_psi": ("内存停顿", "%"),
    "io_psi": ("I/O 停顿", "%"),
    "swap_out": ("换出", "B/s"),
    "gpu": ("GPU 忙碌", "%"),
}


@dataclass(slots=True, frozen=True)
class Consumer:
    pid: int
    start: int
    name: str
    cpu: float | None
    rss: int | None
    read: float | None
    write: float | None
    pinned: bool
    application: str | None = None
    app_name: str | None = None

    def key(self, boot):
        return boot, self.pid, self.start


@dataclass(slots=True, frozen=True)
class Point:
    seq: int
    boot: str
    wall_ms: int
    elapsed_ms: int
    window_ms: int | None
    gap: str | None
    cpu: float | None
    memory: float | None
    disk_read: float | None
    disk_write: float | None
    net_down: float | None
    net_up: float | None
    cpu_psi: float | None
    mem_psi: float | None
    io_psi: float | None
    swap_out: float | None
    gpu: float | None
    tasks: tuple
    sources: tuple

    @property
    def key(self):
        return self.boot, self.seq, self.wall_ms


def complete_sum(rows, field):
    values = [item.get(field) for item in rows]
    if not values or any(value is None for value in values):
        return None
    return sum(values)


def endpoints(system):
    # Partitions and virtual mappings repeat their underlying device I/O.
    disks = [d for d in system.get("disks", {}).values() if d["layer"] == "device"]
    nets = [n for n in system.get("interfaces", {}).values() if n["physical"]]
    return disks, nets


def digest(frame, pins, top=TOP):
    sys = frame.get("system") or {}
    disks, nets = endpoints(sys)
    memory = frame.get("memory")
    used = memory and memory.get("used")
    gpu = (frame.get("hardware") or {}).get("gpu_busy")
    tasks = frame["processes"]

    def pressure(resource):
        return sys.get("pressure", {}).get(resource, {}).get("stalled")

    def disk_usage(task):
        rates = task.get("io_rates") or {}
        return (rates.get("read") or 0) + (rates.get("write") or 0)

    chosen = {}
    for column in ("cpu", "rss", "io"):
        def value(p, field=column):
            return disk_usage(p) if field == "io" else p.get(field)
        candidates = (p for p in tasks if value(p) is not None and (column != "io" or value(p) > 0))
        for task in nlargest(top, candidates, key=value):
            chosen[identity(frame, task)] = task
    partner_count = 0
    for task in tasks:
        if task.get("gallery") and partner_count < PARTNER_LIMIT:
            chosen[identity(frame, task)] = task
            partner_count += 1
        elif pins:
            key = identity(frame, task)
            if key in pins:
                chosen[key] = task
    compact = []
    for key, task in chosen.items():
        io = task.get("io_rates") or {}
        scope = application_key(task)
        group = name = None
        if scope and task.get("uid") is not None:
            # Keep only a local opaque grouping key, not a cgroup path.
            source = f"{frame['boot']}:{task['uid']}:{scope}"
            group = blake2s(source.encode(), digest_size=16).hexdigest()
            name = display_name(scope)
        compact.append(Consumer(task["pid"], task["start"], task_name(task), task.get("cpu"),
                                task.get("rss"), io.get("read"), io.get("write"), key in pins, group, name))
    return Point(frame["sequence"], frame["boot"], frame["wall_ms"], frame["elapsed_ms"],
                 frame.get("window_ms"), None, (frame.get("cpu") or {}).get("busy"),
                 used / memory["total"] * 100 if used is not None and memory["total"] else None,
                 complete_sum(disks, "read_bps"), complete_sum(disks, "write_bps"),
                 complete_sum(nets, "rx_bps"), complete_sum(nets, "tx_bps"),
                 pressure("cpu"), pressure("memory"), pressure("io"), sys.get("swap_out_bps"),
                 gpu, tuple(compact), (len(disks), len(nets), (frame.get("hardware") or {}).get("gpu_state")))


def matching_consumers(point, query):
    word = query.strip().casefold()
    if word.isdecimal():
        return [task for task in point.tasks if str(task.pid) == word]
    return [task for task in point.tasks if word in task.name.casefold() or word in (task.app_name or "").casefold()]


def find_consumer(points, query, before=None):
    if not query.strip():
        return None
    end = next((i for i, p in enumerate(points) if p.key == before), len(points))
    for offset in range(len(points)):
        point = points[end - offset - 1]
        if matching_consumers(point, query):
            return point
    return None


def gap_reason(prev, point, expected_ms):
    if prev.boot != point.boot or point.seq <= prev.seq:
        return "启动会话已变化"
    elapsed = point.elapsed_ms - prev.elapsed_ms
    if elapsed < 0:
        return "采样时钟回退"
    drift = point.wall_ms - prev.wall_ms - elapsed
    if abs(drift) > max(1500, expected_ms):
        return "休眠或时钟调整"
    if point.seq != prev.seq + 1 or elapsed > 2.5 * expected_ms:
        return "丢样或采样延迟"
    return None


class Timeline:
    def __init__(self, minutes=15, capacity=14401):
        self.points = deque(maxlen=capacity)
        self.expected_ms = 1000
        self.minutes = minutes
        self.gaps = 0
        self._span_ms = 0
        self._weights = deque()
        self._items = 0
        self.next_gap = None

    def set_minutes(self, value):
        if value not in (15, 30, 60):
            raise ValueError("unsupported retention")
        self.minutes = value
        self._trim()

    @property
    def estimated_bytes(self):
        overhead = getsizeof(self.points) + getsizeof(self._weights)
        if not self.points:
            return overhead
        # Sample the current shape, counting scalar referents separately.
        # Shared names and boot IDs can make this a conservative estimate.
        current = self.points[-1]
        fixed = getsizeof(current) + sum(getsizeof(getattr(current, field))
                                        for field in Point.__slots__ if field != "tasks")
        sample = current.tasks[:8]
        tasks = sum(getsizeof(task) + sum(getsizeof(getattr(task, k)) for k in Consumer.__slots__)
                    for task in sample)
        return overhead + fixed * len(self.points) + self._items * (tasks // max(1, len(sample)))

    def _discard(self):
        point = self.points.popleft()
        self._items -= len(point.tasks)
        self.gaps -= bool(point.gap)
        if self._weights:
            self._span_ms -= self._weights.popleft()

    def _trim(self):
        while len(self.points) > 1 and (self._span_ms > self.minutes * 60000 or self._items > 90000):
            self._discard()

    def append(self, frame, pins=frozenset()):
        point = digest(frame, pins)
        if self.points:
            gap = self.next_gap or ("休眠后重新建立基线" if frame.get("suspended_ms")
                                    else gap_reason(self.points[-1], point, self.expected_ms))
            if gap:
                point = replace(point, gap=gap)
        self.next_gap = None
        return self.remember(point)

    def remember(self, point):
        """Use the same capacity and time accounting for new and transferred points."""
        if len(self.points) == self.points.maxlen:
            self._discard()
        if point.gap:
            self.gaps += 1
        if self.points:
            prev = self.points[-1]
            step = point.elapsed_ms - prev.elapsed_ms
            if step < 0 or prev.boot != point.boot:
                step = self.expected_ms
            self._weights.append(step)
            self._span_ms += step
        self.points.append(point)
        self._items += len(point.tasks)
        self._trim()
        return point

    def clear(self):
        self.next_gap = None
        self.points.clear()
        self._weights.clear()
        self._span_ms = self._items = self.gaps = 0


def segments(points):
    spans = []
    for point in points:
        if not spans or point.gap:
            spans.append([])
        spans[-1].append(point)
    return spans


def select_peak(points, metric):
    return max((p for p in points if getattr(p, metric) is not None),
               key=lambda p: getattr(p, metric), default=None)


def aggregate(points, buckets, metric):
    """Downsample for rendering. Keep original time and identity, including gaps."""
    output = []
    for run in segments(points):
        n = max(1, ceil(len(run) / max(1, buckets)))
        for first in range(0, len(run), n):
            block = run[first:first + n]
            if any(getattr(p, metric) is None for p in block):
                output.extend(block)
            else:
                peak = select_peak(block, metric)
                if block[0].gap and peak is not block[0]:
                    output.append(block[0])
                output.append(peak)
    return output


def evidence(point):
    """Return observations and suggested checks. No automated attribution."""
    if point is None:
        return []
    result = []
    if (point.cpu or 0) >= 85 or (point.cpu_psi or 0) >= 10:
        result.append(("CPU 繁忙", f"忙碌 {percent(point.cpu)}，等待 {percent(point.cpu_psi)}", "核对当时的单核占用与运行队列"))
    elif any((task.cpu or 0) >= 85 for task in point.tasks):
        result.append(("单进程 CPU 峰值", f"最高 {percent(max(t.cpu or 0 for t in point.tasks))}", "检查工作线程与同窗 CPU 等待"))
    if (point.memory or 0) >= 90 or (point.mem_psi or 0) >= 5 or (point.swap_out or 0) >= 1_048_576:
        result.append(("内存压力", f"占用 {percent(point.memory)}，停顿 {percent(point.mem_psi)}", "比较换出和 PSS，勿累加共享页"))
    if (point.io_psi or 0) >= 5 or (point.disk_write or 0) >= 32 * 1024**2:
        result.append(("磁盘活动", f"写入 {size(point.disk_write)}/s，停顿 {percent(point.io_psi)}", "核对写缓存及设备延迟"))
    if (point.gpu or 0) >= 90:
        result.append(("GPU 繁忙", f"引擎占用 {percent(point.gpu)}", "按设备核对引擎和任务归属"))
    return result


def describe(point):
    if point is None:
        return "此时段没有采样数据"
    findings = evidence(point)
    if not findings:
        return "所选采样点未触发压力阈值"
    return "  ·  ".join(f"{title}   {reading}。{next_step}" for title, reading, next_step in findings)


def events(points):
    found = []
    active = {}
    for point in points:
        if point.gap:
            active.clear()
        alerts = evidence(point)
        for title, reading, hint in alerts:
            if title not in active:
                item = {"title": title, "first": point, "last": point, "reading": reading, "hint": hint}
                active[title] = item
                found.append(item)
            else:
                active[title]["last"] = point
        present = {a[0] for a in alerts}
        active = {title: item for title, item in active.items() if title in present}
    return found
