"""Bounded, local sampling history. Every point is immutable and read-only."""

from collections import deque
from dataclasses import dataclass, replace
from hashlib import blake2s
from heapq import nlargest
from math import ceil, isfinite
from sys import getsizeof

from diagnostics import describe, events, evidence
from groups import application_key, display_name, task_name
from model import cpu_warning, disk_problem, identity

__all__ = [
    "CPU_DRIVERS",
    "METRICS",
    "PARTNER_LIMIT",
    "SENSOR_METRICS",
    "TASK_LIMIT",
    "TOP",
    "Consumer",
    "Point",
    "Timeline",
    "aggregate",
    "complete_sum",
    "describe",
    "digest",
    "endpoints",
    "events",
    "evidence",
    "find_consumer",
    "gap_reason",
    "matching_consumers",
    "recorded_label",
    "segments",
    "select_peak",
    "sensor_context",
]

TOP = 5
TASK_LIMIT = 90_000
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
    "swap_in": ("换入", "B/s"),
    "cpu_mhz": ("平均 CPU 频率", "MHz"),
    "cpu_temp": ("最高 CPU 温度", "°C"),
    "gpu_temp": ("最高 GPU 温度", "°C"),
}
SENSOR_METRICS = frozenset(("gpu", "cpu_mhz", "cpu_temp", "gpu_temp"))
CPU_DRIVERS = frozenset(("coretemp", "k10temp", "k8temp", "zenpower", "cpu_thermal", "x86_pkg_temp"))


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

    @property
    def io_rate(self):
        if self.read is None or self.write is None:
            return None
        return self.read + self.write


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
    swap_in: float | None = None
    cpu_mhz: float | None = None
    cpu_temp: float | None = None
    gpu_temp: float | None = None
    sensor_ms: int | None = None
    cpu_ticks: int | None = None
    cpu_expected: float | None = None

    @property
    def cpu_warning(self):
        return cpu_warning(self.cpu_ticks, self.cpu_expected) if self.cpu is None else ""

    @property
    def max_task_cpu(self):
        """Highest recorded single-process reading, in units of one logical CPU."""
        return max((task.cpu for task in self.tasks if task.cpu is not None), default=None)

    @property
    def key(self):
        return self.boot, self.seq, self.wall_ms

    def measured_at(self, metric):
        if metric in SENSOR_METRICS and self.sensor_ms is not None:
            return self.sensor_ms
        return self.wall_ms


def sensor_context(hardware):
    """Retain limited summary values, not raw labels, paths or device addresses."""
    def valid(value, low, high):
        return type(value) in (float, int) and isfinite(value) and low <= value <= high

    frequencies = [v for v in hardware.get("frequencies", {}).values() if valid(v, 0, 1_000_000)]
    cpu = (row.get("value") for row in hardware.get("sensors", ())
           if row.get("chip", "").lower() in CPU_DRIVERS and row.get("unit") == "°C")
    gpu = (row.get("temperature") for row in hardware.get("cards", ()))
    return (
        sum(frequencies) / len(frequencies) if frequencies else None,
        max((v for v in cpu if valid(v, -273.15, 250)), default=None),
        max((v for v in gpu if valid(v, -273.15, 250)), default=None),
        hardware.get("wall_ms"),
    )


def complete_sum(rows, field):
    values = [item.get(field) for item in rows]
    if not values or any(value is None for value in values):
        return None
    return sum(values)


def endpoints(system):
    # Partitions and virtual mappings repeat their underlying device I/O.
    disks = [d for d in system.get("disks", {}).values() if d.get("layer") == "device"]
    nets = [n for n in system.get("interfaces", {}).values() if n.get("physical") is True]
    return disks, nets


def recorded_label(value, limit):
    """Keep untrusted display labels readable without changing process identity."""
    if value is None:
        return None
    value = value[:limit]
    if value.isprintable():
        return value
    return "".join(c if c.isprintable() else " " if c.isspace() else "�" for c in value)


def digest(frame, pins, top=TOP):
    sys = frame.get("system") or {}
    disks, nets = endpoints(sys)
    disks_complete = disk_problem(sys) is None
    network_complete = "/proc/net/dev" not in sys.get("errors", {}) and all(
        n.get("physical") is not None for n in sys.get("interfaces", {}).values()
    )
    memory = frame.get("memory")
    used = memory and memory.get("used")
    hardware = frame.get("hardware") or {}
    gpu = hardware.get("gpu_busy")
    tasks = frame["processes"]

    def pressure(resource):
        return sys.get("pressure", {}).get(resource, {}).get("stalled")

    chosen = {}

    def retain(rows):
        # Match the timeline's PID tie-breaker, independent of procfs order.
        for _, task in nlargest(top, rows, key=lambda row: (row[0], -row[1]["pid"])):
            chosen[identity(frame, task)] = task

    retain((p["cpu"], p) for p in tasks if p.get("cpu") is not None)
    retain((p["rss"], p) for p in tasks if p.get("rss") is not None)
    # Separate charts need their own leaders. A single known direction is
    # usable on that chart, but cannot compete with a measured read+write total.
    readers, writers, combined = [], [], []
    for task in tasks:
        rates = task.get("io_rates")
        if not rates:
            continue
        read, write = rates.get("read"), rates.get("write")
        if read:
            readers.append((read, task))
        if write:
            writers.append((write, task))
        if read is not None and write is not None and (read or write):
            combined.append((read + write, task))
    retain(readers)
    retain(writers)
    retain(combined)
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
            name = recorded_label(display_name(scope), 256)
        label = recorded_label(task_name(task), 128)
        compact.append(Consumer(task["pid"], task["start"], label, task.get("cpu"),
                                task.get("rss"), io.get("read"), io.get("write"), key in pins, group, name))
    cpu = frame.get("cpu") or {}
    expected = cpu.get("expected_ticks")
    return Point(frame["sequence"], frame["boot"], frame["wall_ms"], frame["elapsed_ms"],
                 frame.get("window_ms"), None, cpu.get("busy"),
                 used / memory["total"] * 100 if used is not None and memory["total"] else None,
                 complete_sum(disks, "read_bps") if disks_complete else None,
                 complete_sum(disks, "write_bps") if disks_complete else None,
                 complete_sum(nets, "rx_bps") if network_complete else None,
                 complete_sum(nets, "tx_bps") if network_complete else None,
                 pressure("cpu"), pressure("memory"), pressure("io"), sys.get("swap_out_bps"),
                 gpu, tuple(compact), (len(disks), len(nets), recorded_label(hardware.get("gpu_state"), 256)),
                 sys.get("swap_in_bps"), *sensor_context(hardware),
                 cpu.get("elapsed_ticks") if expected is not None else None, expected)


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


def _record_size(record):
    """Shallow size of a slotted record and its fields, excluding shared flags."""
    total = getsizeof(record)
    for field in record.__slots__:
        value = getattr(record, field)
        if value is not None and not isinstance(value, bool):
            total += getsizeof(value)
    return total


def _sample_size(point):
    # The two tuple headers are included in the point. Count their contents
    # separately. Shared labels may be counted more than once in this estimate.
    return (_record_size(point)
            + sum(_record_size(task) for task in point.tasks)
            + sum(getsizeof(value) for value in point.sources if value is not None))


class Timeline:
    def __init__(self, minutes=15, capacity=14401):
        self.points = deque(maxlen=capacity)
        self.expected_ms = 1000
        self.minutes = minutes
        self.gaps = 0
        self._span_ms = 0
        self._weights = deque()
        self._items = 0
        self._sizes = deque()
        self._sample_bytes = 0
        self.next_gap = None

    def set_minutes(self, value):
        if value not in (15, 30, 60):
            raise ValueError("unsupported retention")
        self.minutes = value
        self._trim()

    @property
    def task_count(self):
        return self._items

    @property
    def estimated_bytes(self):
        overhead = getsizeof(self.points) + getsizeof(self._weights) + getsizeof(self._sizes)
        return overhead + (len(self._weights) + len(self._sizes)) * getsizeof(0) + self._sample_bytes

    def _discard(self):
        point = self.points.popleft()
        self._sample_bytes -= self._sizes.popleft()
        self._items -= len(point.tasks)
        self.gaps -= bool(point.gap)
        if self._weights:
            self._span_ms -= self._weights.popleft()

    def _trim(self):
        while len(self.points) > 1 and (self._span_ms > self.minutes * 60000 or self._items > TASK_LIMIT):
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
        size = _sample_size(point)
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
        self._sizes.append(size)
        self._sample_bytes += size
        self._items += len(point.tasks)
        self._trim()
        return point

    def clear(self):
        self.next_gap = None
        self.points.clear()
        self._weights.clear()
        self._sizes.clear()
        self._span_ms = self._items = self._sample_bytes = self.gaps = 0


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


def aggregate(points, buckets, metric, *, focus=None):
    """Keep both extrema, segment edges and the cursor in sampling order."""
    output = []
    for run in segments(points):
        n = max(1, ceil(len(run) / max(1, buckets)))
        if n <= 4:
            output.extend(run)
            continue
        for first in range(0, len(run), n):
            block = run[first:first + n]
            values = [getattr(p, metric) for p in block]
            if None in values:
                # A metric can have a hole even when the rest of the frame is valid.
                output.extend(block)
                continue
            indices = {0, len(block) - 1, values.index(min(values)), values.index(max(values))}
            if focus is not None:
                indices.update(i for i, point in enumerate(block) if point is focus)
            output.extend(block[i] for i in sorted(indices))
    return output
