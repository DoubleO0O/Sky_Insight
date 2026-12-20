"""Explain observations in a recorded window without assigning causality."""

from collections import deque
from dataclasses import dataclass, field
from functools import partial

from model import percent, size, stamp

MIB = 1024**2
CPU_THRESHOLD = 85
STALL_THRESHOLD = 5
CPU = "CPU 繁忙"
SINGLE = "单进程 CPU 峰值"
MEMORY = "内存压力"
IO = "磁盘活动"
GPU = "GPU 繁忙"
HEAT = "温度偏高"
TIPS = {
    CPU: "核对同窗逐核占用、等待和 CPU 频率",
    SINGLE: "核对该进程的工作线程与整机等待",
    MEMORY: "对照换页和 PSS，避免重复计算共享页",
    IO: "核对写缓存、进程实际 I/O 和设备延迟",
    GPU: "按设备核对引擎和客户端归属",
    HEAT: "核对传感器与驱动的温度阈值，结合负载检查频率变化",
}


def rate(value, binary=True):
    return "缺测" if value is None else f"{size(value, binary)}/s"


def quantity(value, unit):
    return "缺测" if value is None else f"{value:.1f} {unit}"


@dataclass(order=True, slots=True, frozen=True)
class Trigger:
    """Compare only active triggers. Equal readings keep the earliest point."""

    priority: int
    value: float
    metric: str = field(compare=False)


def indicators(p):
    """Rank the measurement that the chart will actually show."""
    if (p.cpu or 0) >= CPU_THRESHOLD:
        yield CPU, Trigger(2, p.cpu, "cpu")
    elif (p.cpu_psi or 0) >= 10:
        yield CPU, Trigger(1, p.cpu_psi, "cpu_psi")
    else:
        highest = p.max_task_cpu
        if highest is not None and highest >= CPU_THRESHOLD:
            yield SINGLE, Trigger(1, highest, "max_task_cpu")
    if (p.mem_psi or 0) >= STALL_THRESHOLD:
        yield MEMORY, Trigger(3, p.mem_psi, "mem_psi")
    elif max(p.swap_in or 0, p.swap_out or 0) >= MIB:
        metric = "swap_in" if (p.swap_in or 0) > (p.swap_out or 0) else "swap_out"
        yield MEMORY, Trigger(2, getattr(p, metric), metric)
    elif (p.memory or 0) >= 90:
        yield MEMORY, Trigger(1, p.memory, "memory")
    if (p.io_psi or 0) >= STALL_THRESHOLD:
        yield IO, Trigger(2, p.io_psi, "io_psi")
    elif (p.disk_read or 0) + (p.disk_write or 0) >= 32 * MIB:
        metric = (
            "disk_read" if (p.disk_read or 0) > (p.disk_write or 0) else "disk_write"
        )
        yield IO, Trigger(1, getattr(p, metric), metric)
    if (p.gpu or 0) >= 90:
        yield GPU, Trigger(1, p.gpu, "gpu")
    highest = max(p.cpu_temp or 0, p.gpu_temp or 0)
    if highest >= 90:
        metric = "cpu_temp" if (p.cpu_temp or 0) >= (p.gpu_temp or 0) else "gpu_temp"
        yield HEAT, Trigger(1, highest, metric)


def observation(kind, p, binary=True):
    if kind == CPU:
        return f"忙碌 {percent(p.cpu)}，等待 {percent(p.cpu_psi)}"
    if kind == SINGLE:
        return f"单核口径最高 {percent(p.max_task_cpu)}"
    if kind == MEMORY:
        return (
            f"占用 {percent(p.memory)}，停顿 {percent(p.mem_psi)}，"
            f"换入 {rate(p.swap_in, binary)}，换出 {rate(p.swap_out, binary)}"
        )
    if kind == IO:
        return (
            f"读取 {rate(p.disk_read, binary)}，写入 {rate(p.disk_write, binary)}，"
            f"停顿 {percent(p.io_psi)}"
        )
    if kind == HEAT:
        return f"CPU {quantity(p.cpu_temp, '°C')}，GPU {quantity(p.gpu_temp, '°C')}"
    return f"设备忙碌最高 {percent(p.gpu)}"


def assessment(kind, p):
    if kind == CPU and (p.cpu or 0) >= CPU_THRESHOLD and (p.cpu_psi or 0) >= 10:
        return "疑似 CPU 争用"
    if (
        kind == MEMORY
        and (p.mem_psi or 0) >= STALL_THRESHOLD
        and (
            (p.memory or 0) >= 90 or (p.swap_out or 0) >= MIB or (p.swap_in or 0) >= MIB
        )
    ):
        return "疑似内存瓶颈"
    if (
        kind == IO
        and (p.io_psi or 0) >= STALL_THRESHOLD
        and (p.disk_read or 0) + (p.disk_write or 0) >= 32 * MIB
    ):
        return "疑似 I/O 瓶颈"
    return "同期观测"


def context(p):
    when = stamp(p.sensor_ms) if p.sensor_ms is not None else "采集时间未知"
    return (
        f"传感器 {when}   ·   CPU {quantity(p.cpu_temp, '°C')}，"
        f"平均 {quantity(p.cpu_mhz, 'MHz')}   ·   GPU {percent(p.gpu)}，"
        f"{quantity(p.gpu_temp, '°C')}"
    )


def missing(p):
    fields = (
        (p.cpu_warning or "整机 CPU", p.cpu),
        ("内存占用", p.memory),
        ("CPU PSI", p.cpu_psi),
        ("内存 PSI", p.mem_psi),
        ("I/O PSI", p.io_psi),
        ("换入", p.swap_in),
        ("换出", p.swap_out),
        ("磁盘读", p.disk_read),
        ("磁盘写", p.disk_write),
        ("网络接收", p.net_down),
        ("网络发送", p.net_up),
        ("CPU 温度", p.cpu_temp),
        ("CPU 频率", p.cpu_mhz),
        ("GPU 温度", p.gpu_temp),
        ("GPU 利用率", p.gpu),
    )
    return "、".join(name for name, value in fields if value is None)


def related(kind, p, binary=True):
    if kind in (GPU, HEAT):
        return "不可将设备读数分摊到进程"
    if kind == IO:

        def score(task):
            return task.io_rate or 0

        formatter = partial(rate, binary=binary)
        label = "同期读写"
    elif kind == MEMORY:

        def score(task):
            return task.rss or 0

        formatter = partial(size, binary=binary)
        label = "同期 RSS"
    else:

        def score(task):
            return task.cpu or 0

        formatter = percent
        label = "同期进程 CPU"
    top = sorted((t for t in p.tasks if score(t) > 0), key=score, reverse=True)[:2]
    if not top:
        return "没有可核对的同期进程读数"
    return (
        label
        + "  "
        + "、".join(f"{t.name}（{t.pid}）{formatter(score(t))}" for t in top)
    )


def evidence(point, binary=True):
    if point is None:
        return []
    return [
        (kind, observation(kind, point, binary), TIPS[kind]) for kind, _ in indicators(point)
    ]


def describe(point, binary=True):
    if point is None:
        return "此时段没有采样数据"
    findings = evidence(point, binary)
    if not findings:
        return "所选采样点未触发压力阈值"
    return "\n".join(
        f"{assessment(kind, point)} · {kind}   {reading}。{hint}"
        for kind, reading, hint in findings
    )


@dataclass(slots=True)
class Event:
    title: str
    first: object
    last: object
    peak: object
    score: Trigger
    count: int | None = 1
    _last_probe: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self):
        if self.title in (GPU, HEAT):
            self._last_probe = self.first.sensor_ms
            if self._last_probe is None:
                self.count = None

    def extend(self, point, score):
        self.last = point
        if self.title in (GPU, HEAT):
            # Older records can contain a reading without a probe timestamp.
            # Compare it for the peak, but keep the last known probe for deduplication.
            if point.sensor_ms is None:
                self.count = None
            elif point.sensor_ms == self._last_probe:
                return
            else:
                self._last_probe = point.sensor_ms
        if self.count is not None:
            self.count += 1
        if score > self.score:
            self.peak = point
            self.score = score

    @property
    def coverage_ms(self):
        if self.title in (GPU, HEAT):
            return None
        length = (
            self.last.elapsed_ms - self.first.elapsed_ms + (self.first.window_ms or 0)
        )
        return length or None

    @property
    def duration(self):
        if self.count is None:
            return "缺少探测时间，探测次数和持续时间未知"
        if self.coverage_ms is not None:
            return f"约 {self.coverage_ms / 1000:.2f} 秒，{self.count} 点"
        if self.count > 1 and self.title in (GPU, HEAT):
            return f"{self.count} 次独立探测，期间连续性未知"
        return "单点，持续时间未知"

    @property
    def reading(self):
        return observation(self.title, self.peak)

    @property
    def metric(self):
        return self.score.metric

    @property
    def assessment(self):
        return assessment(self.title, self.peak)

    @property
    def missing(self):
        return missing(self.peak)

    @property
    def related(self):
        return related(self.title, self.peak)

    @property
    def context(self):
        return context(self.peak)

    @property
    def hint(self):
        return TIPS[self.title]


def events(points, limit=None):
    found = deque(maxlen=limit)
    active = {}
    previous = None
    for point in points:
        if (
            previous is None
            or point.gap
            or point.boot != previous.boot
            or point.seq != previous.seq + 1
            or point.elapsed_ms <= previous.elapsed_ms
            or point.window_ms is None
            or abs(point.elapsed_ms - previous.elapsed_ms - point.window_ms) > 2
        ):
            active.clear()
        ongoing = {}
        for title, score in indicators(point):
            item = active.get(title)
            if item is None:
                item = Event(title, point, point, point, score)
                found.append(item)
            else:
                item.extend(point, score)
            ongoing[title] = item
        active = ongoing
        previous = point
    return list(found)
