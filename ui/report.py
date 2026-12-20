"""Export explicit numerical fields. No executable names, addresses or host identifiers."""

import csv
import hashlib
import io
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path

from history import METRICS, SENSOR_METRICS, TOP, select_peak
from publication import parent_handle, publish_new, staging

MEMBER_METRICS = {
    "cpu": ("cpu", "%"),
    "memory": ("rss", "B"),
    "disk_read": ("read", "B/s"),
    "disk_write": ("write", "B/s"),
}
GAPS = ("启动会话已变化", "休眠或时钟调整", "丢样或采样延迟", "记录已暂停", "记录时段间断",
        "采样时钟回退", "休眠后重新建立基线", "前后台切换，重新建立基线", "长期记录暂停或丢样", "重新开始长期记录")
FORMATS = {"txt": "中文摘要", "csv": "CSV 表格", "json": "JSON 数据", "png": "脱敏截图"}


def safe_number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def measure(value, unit):
    if value is None:
        return "无有效读数"
    if unit == "%":
        return f"{value:.1f}%"
    return f"{value:,.2f} {unit}"


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


class Report:
    def __init__(self, points, metrics, *, task=None, application=None):
        self.points = tuple(points)
        self.metrics = tuple(dict.fromkeys(metrics))
        if not self.points or not self.metrics or any(m not in METRICS for m in self.metrics):
            raise ValueError("请选择有效的时段与指标")
        if task is not None and application is not None:
            raise ValueError("请选择一个应用或一个进程")
        self.task = task
        self.application = application
        self.include_members = task is not None or application is not None
        self.member_fields = {
            MEMBER_METRICS[m][0]: MEMBER_METRICS[m][1] for m in self.metrics if m in MEMBER_METRICS
        }
        if self.include_members and not self.member_fields:
            raise ValueError("进程报告需包含 CPU、内存或磁盘指标")
        self.aliases = {}
        self.peaks = {}
        self.missing = {}
        self.member_peaks = {}
        self.member_samples = 0
        self.gaps = sum(bool(p.gap) for p in self.points)
        for field in self.metrics:
            peak = select_peak(self.points, field)
            self.peaks[field] = {"wall_ms": peak.measured_at(field), "value": getattr(peak, field)} if peak else None
            self.missing[field] = sum(safe_number(getattr(p, field)) is None for p in self.points)
        if self.include_members:
            for p in self.points:
                entries = self.members(p)
                self.member_samples += bool(entries)
                for item in entries:
                    for field, value in item["values"].items():
                        previous = self.member_peaks.get(field)
                        if value is not None and (previous is None or value > previous["value"]):
                            self.member_peaks[field] = {
                                "value": value,
                                "wall_ms": p.wall_ms,
                                "alias": item["alias"],
                            }
            if not self.aliases:
                raise ValueError("所选时段内未保留这个对象")

    def members(self, point):
        entries = []
        if not self.include_members:
            return entries
        for consumer in point.tasks:
            key = consumer.key(point.boot)
            if self.task is not None and self.task != key:
                continue
            if self.application is not None and self.application != consumer.application:
                continue
            if key not in self.aliases:
                self.aliases[key] = f"进程 {len(self.aliases) + 1}"
            values = {field: safe_number(getattr(consumer, field)) for field in self.member_fields}
            entries.append(
                {
                    "alias": self.aliases[key],
                    "values": values,
                    "missing": [m for m, v in values.items() if v is None],
                }
            )
        return entries

    def sample(self, p):
        values = {field: safe_number(getattr(p, field)) for field in self.metrics}
        gap = p.gap if p.gap in GAPS else "采样中断" if p.gap else None
        row = {
            "wall_ms": p.wall_ms,
            "utc": utc(p.wall_ms),
            "window_ms": p.window_ms,
            "gap": gap,
            "values": values,
            "missing": [k for k, v in values.items() if v is None],
        }
        if SENSOR_METRICS.intersection(self.metrics):
            row["sensor_ms"] = p.sensor_ms
        if "cpu" in self.metrics and p.cpu_expected is not None:
            row["cpu_ticks"] = {"observed": p.cpu_ticks, "expected": p.cpu_expected}
            if p.cpu_warning:
                row["cpu_status"] = "计时异常"
        if self.include_members:
            row["members"] = self.members(p)
            row["coverage"] = "仅已记录成员" if row["members"] else "未保留或已退出"
        return row

    def clock_note(self):
        if "cpu" in self.metrics and (skipped := sum(bool(p.cpu_warning) for p in self.points)):
            return f"整机 CPU 计时异常 {skipped} 次，已从峰值中排除。进程计时单独计算。"
        return ""

    def member_summary(self):
        if not self.include_members:
            return
        yield f"已记录成员 {len(self.aliases)} 个，覆盖 {self.member_samples} 个采样点"
        yield f"仅含各榜单前 {TOP} 项、固定关注项与已识别的 Gallery 样本。每项列出最高读数及对应进程，RSS 不相加。"
        names = {"cpu": "进程 CPU", "rss": "常驻内存 RSS", "read": "存储读取", "write": "存储写入"}
        for field, unit in self.member_fields.items():
            peak = self.member_peaks.get(field)
            value = (
                f"{peak['alias']}    {measure(peak['value'], unit)}    {utc(peak['wall_ms'])}"
                if peak
                else "缺测"
            )
            yield f"{names[field]}    {value}"

    def summary(self):
        yield "天空洞察 · 监控摘要"
        yield f"时间范围（UTC）  {utc(self.points[0].wall_ms)} 至 {utc(self.points[-1].wall_ms)}"
        yield f"共 {len(self.points)} 个采样点，间断 {self.gaps} 处。缺测不作为零值参与计算。"
        if note := self.clock_note():
            yield note
        yield "系统峰值"
        for field in self.metrics:
            title, unit = METRICS[field]
            peak = self.peaks[field]
            value = (
                measure(peak["value"], unit) + "  ·  " + utc(peak["wall_ms"])
                if peak
                else f"未获得有效读数（{unit}）"
            )
            yield f"{title}    {value}    缺测 {self.missing[field]} 次"
        yield from self.member_summary()
        timing = "硬件沿用最近一次读数，缺少探测时间时标记所在采样点。" if SENSOR_METRICS.intersection(self.metrics) else ""
        yield "整机 CPU 不含空闲和 I/O 等待，进程按单核 100% 计算。结果已脱敏。" + timing

    def as_json(self):
        meta = {
            "schema": 1,
            "metrics": {
                field: {"name": METRICS[field][0], "unit": METRICS[field][1]} for field in self.metrics
            },
            "peaks": self.peaks,
            "missing": self.missing,
            "time_base": "UTC",
            "redacted": True,
        }
        if self.include_members:
            meta.update(
                member_units=self.member_fields,
                member_peaks=self.member_peaks,
                top_per_ranking=TOP,
                member_cpu="one core = 100%",
            )
        yield encode(meta)[:-1] + b',"samples":[\n'
        for i, p in enumerate(self.points):
            if i:
                yield b",\n"
            yield encode(self.sample(p))
        yield b"\n]}\n"

    def as_csv(self):
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\r\n")
        yield b"\xef\xbb\xbf"
        writer.writerow(
            ("utc", "wall_ms", "window_ms", "source", "metric", "unit", "value", "status", "gap", "sensor_ms")
        )
        for point in self.points:
            row = self.sample(point)
            sources = [("系统", row["values"])]
            sources.extend((item["alias"], item["values"]) for item in row.get("members", ()))
            if self.include_members and not row["members"]:
                sources.append(("未保留或已退出", {k: None for k in self.member_fields}))
            for alias, values in sources:
                for field, value in values.items():
                    unit = METRICS[field][1] if alias == "系统" else self.member_fields[field]
                    writer.writerow(
                        (
                            row["utc"],
                            row["wall_ms"],
                            row["window_ms"],
                            alias,
                            field,
                            unit,
                            value,
                            point.cpu_warning if alias == "系统" and field == "cpu" and point.cpu_warning
                            else "有效" if value is not None else "缺测",
                            row["gap"],
                            row.get("sensor_ms") if field in SENSOR_METRICS else None,
                        )
                    )
            yield buf.getvalue().encode()
            buf.seek(0)
            buf.truncate()

    def chunks(self, kind):
        if kind == "txt":
            yield ("\n".join(self.summary()) + "\n").encode()
        elif kind == "csv":
            yield from self.as_csv()
        elif kind == "json":
            yield from self.as_json()
        elif kind == "png":
            from report_image import render

            yield render(self)
        else:
            raise ValueError("不支持的导出格式")


def preview(doc, kind):
    digest = hashlib.sha256()
    head = bytearray()
    n = 0
    for chunk in doc.chunks(kind):
        digest.update(chunk)
        n += len(chunk)
        if kind == "png" or len(head) < 16000:
            head.extend(chunk if kind == "png" else chunk[: 16000 - len(head)])
    return {"sha256": digest.hexdigest(), "length": n, "preview": bytes(head), "limited": len(head) < n}


def write_new(path, doc, kind, expected, *, image=None):
    """Publish the approved bytes with a no-clobber link in the chosen directory."""
    path = Path(path)
    if not path.is_absolute() or path.name in ("", ".", ".."):
        raise ValueError("需要本地文件路径")
    digest = hashlib.sha256()
    with parent_handle(path) as directory, staging(directory) as (output, temp):
        iterator = (image,) if kind == "png" and image is not None else doc.chunks(kind)
        for chunk in iterator:
            output.write(chunk)
        length = output.tell()
        output.flush()
        os.fsync(output.fileno())
        output.seek(0)
        while length:
            chunk = output.read(min(length, 128 * 1024))
            if not chunk:
                raise ValueError("内容已变化，请重新预览")
            digest.update(chunk)
            length -= len(chunk)
        if output.read(1) or digest.hexdigest() != expected:
            raise ValueError("内容已变化，请重新预览")
        publish_new(path, directory, output, temp)
