"""Explain observations in a recorded window without assigning causality."""

from collections import deque
from dataclasses import dataclass, field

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


def rate(value):
    return "缺测" if value is None else f"{size(value)}/s"


def quantity(value, unit):
    return "缺测" if value is None else f"{value:.1f} {unit}"


def indicators(p):
    """Each score compares the same measurement within one event type."""
    if (p.cpu or 0) >= CPU_THRESHOLD or (p.cpu_psi or 0) >= 10:
        yield CPU, (p.cpu or 0, p.cpu_psi or 0)
    else:
        highest = p.max_task_cpu
        if highest is not None and highest >= CPU_THRESHOLD:
            yield SINGLE, (highest,)
    if (
        (p.memory or 0) >= 90
        or (p.mem_psi or 0) >= STALL_THRESHOLD
        or (p.swap_in or 0) >= MIB
        or (p.swap_out or 0) >= MIB
    ):
        yield (
            MEMORY,
            (p.mem_psi or 0, (p.swap_out or 0) + (p.swap_in or 0), p.memory or 0),
        )
    traffic = (p.disk_read or 0) + (p.disk_write or 0)
    if (p.io_psi or 0) >= STALL_THRESHOLD or traffic >= 32 * MIB:
        yield IO, (p.io_psi or 0, traffic)
    if (p.gpu or 0) >= 90:
        yield GPU, (p.gpu,)
    highest = max(p.cpu_temp or 0, p.gpu_temp or 0)
    if highest >= 90:
        yield HEAT, (highest,)


def observation(kind, p):
    if kind == CPU:
        return f"忙碌 {percent(p.cpu)}，等待 {percent(p.cpu_psi)}"
    if kind == SINGLE:
        return f"单核口径最高 {percent(p.max_task_cpu)}"
    if kind == MEMORY:
        return (
            f"占用 {percent(p.memory)}，停顿 {percent(p.mem_psi)}，"
            f"换入 {rate(p.swap_in)}，换出 {rate(p.swap_out)}"
        )
    if kind == IO:
        return f"读取 {rate(p.disk_read)}，写入 {rate(p.disk_write)}，停顿 {percent(p.io_psi)}"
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
        ("CPU PSI", p.cpu_psi),
        ("内存 PSI", p.mem_psi),
        ("I/O PSI", p.io_psi),
        ("换入", p.swap_in),
        ("换出", p.swap_out),
        ("磁盘读", p.disk_read),
        ("磁盘写", p.disk_write),
        ("CPU 温度", p.cpu_temp),
        ("CPU 频率", p.cpu_mhz),
        ("GPU 温度", p.gpu_temp),
        ("GPU 利用率", p.gpu),
    )
    return "、".join(name for name, value in fields if value is None)


def related(kind, p):
    if kind in (GPU, HEAT):
        return "不可将设备读数分摊到进程"
    if kind == IO:

        def score(task):
            return task.io_rate or 0

        formatter = rate
        label = "同期读写"
    elif kind == MEMORY:

        def score(task):
            return task.rss or 0

        formatter = size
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


def evidence(point):
    if point is None:
        return []
    return [
        (kind, observation(kind, point), TIPS[kind]) for kind, _ in indicators(point)
    ]


def describe(point):
    if point is None:
        return "此时段没有采样数据"
    findings = evidence(point)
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
    score: tuple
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
        """Display a measured trigger at the peak, even when the first trigger differed."""
        p = self.peak
        if self.title == SINGLE:
            return "max_task_cpu"
        if self.title == CPU:
            return "cpu" if (p.cpu or 0) >= CPU_THRESHOLD else "cpu_psi"
        if self.title == MEMORY:
            if (p.mem_psi or 0) >= STALL_THRESHOLD:
                return "mem_psi"
            if max(p.swap_in or 0, p.swap_out or 0) >= MIB:
                return "swap_in" if (p.swap_in or 0) > (p.swap_out or 0) else "swap_out"
            return "memory"
        if self.title == IO:
            if (p.io_psi or 0) >= STALL_THRESHOLD:
                return "io_psi"
            return (
                "disk_read"
                if (p.disk_read or 0) > (p.disk_write or 0)
                else "disk_write"
            )
        if self.title == HEAT:
            return "cpu_temp" if (p.cpu_temp or 0) >= (p.gpu_temp or 0) else "gpu_temp"
        if self.title == GPU:
            return "gpu"
        raise ValueError("Unknown pressure event")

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
