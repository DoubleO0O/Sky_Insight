"""An at-a-glance view built from the exact same stream as the live table."""
from gi.repository import Gtk, Pango

from history import evidence
from model import percent, size, stamp
from widgets import Metric, box, button, label

COLOURS = {
    "cpu": (0.14, 0.43, 0.91), "memory": (0.02, 0.60, 0.47),
    "disk_write": (0.82, 0.42, 0.13), "net_down": (0.37, 0.30, 0.78),
    "gpu": (0.08, 0.54, 0.66), "cpu_psi": (0.80, 0.29, 0.40),
}


def speed(value, binary=True, bits=False):
    if value is None:
        return "—"
    if bits:
        return size(value * 8, False).replace("B", "bit") + "/s"
    return size(value, binary) + "/s"


class Overview:
    def __init__(self, app):
        self.app = app
        self.widget = box(True, 14, "content")
        top = box(spacing=12)
        top.append(label("系统总览", "title", hexpand=True))
        self.timestamp = label("正在为各项指标建立基线", "caption")
        top.append(self.timestamp)
        self.widget.append(top)
        self.body = box(True, spacing=12)
        scroll = Gtk.ScrolledWindow(child=self.body, hexpand=True, vexpand=True)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.widget.append(scroll)
        self.cards = {}
        grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=7, row_spacing=7,
                           min_children_per_line=1, max_children_per_line=3, homogeneous=True,
                           valign=Gtk.Align.START, activate_on_single_click=True)
        self.body.append(grid)
        self.order = []
        for metric, title, hint in (
            ("cpu", "处理器  CPU", "整机忙碌时间，不计空闲和 I/O 等待"),
            ("memory", "物理内存", "已用量为总量减去可用量。曲线按百分比绘制"),
            ("gpu", "图形处理器", "睡眠时不主动唤醒独立显卡。多设备详情见硬件页"),
            ("disk_write", "磁盘写入", "整盘写入，不叠加分区、映射设备或内存盘"),
            ("net_down", "网络接收", "仅汇总设备接口，虚拟网卡和回环在详情中单列"),
            ("cpu_psi", "CPU 等待  PSI", "采样期内至少一项任务因 CPU 不可用而等待的时间比例"),
        ):
            card = Metric(title, COLOURS[metric], hint + "。点击进入历史回溯。")
            card.widget.set_size_request(234, 97)
            self.cards[metric] = card
            self.order.append(metric)
            grid.append(card.widget)
        grid.connect("child-activated", self.open_history)
        self.bottom = box(spacing=12, homogeneous=True)
        self.body.append(self.bottom)
        self.rows = []
        for metric, heading in (("cpu", "占用 CPU 较多"), ("rss", "占用内存较多")):
            pane = box(True, 8, "surface")
            pane.add_css_class("history-panel")
            header = box()
            header.append(label(heading, "section-title", hexpand=True))
            header.append(button("查看全部", lambda _, field=metric: self.open_processes(field)))
            pane.append(header)
            group = []
            for i in range(5):
                row = box(spacing=8)
                row.append(label(f"{i+1:02d}", "caption"))
                name = label("—", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
                number = label("", "cpu-cell", align=1)
                row.append(name)
                row.append(number)
                pane.append(row)
                group.append((name, number))
            self.rows.append((metric, group))
            self.bottom.append(pane)
        self.alert = label("", "muted", wrap=True)
        self.body.append(self.alert)
        self.body.append(label("进程按单核 100% 排名。RSS 包含共享页。缺测显示为横线，图表在采样中断处断开。", "caption", wrap=True))

    def open_processes(self, field):
        self.app.open_page("tasks")
        self.app.sort.set_selected(0 if field == "cpu" else 1)

    def open_history(self, grid, child):
        self.app.history_page.picker.set_selected(tuple(self.app.history_metrics).index(self.order[child.get_index()]))
        self.app.open_page("history")

    def show(self):
        table = self.app.table
        timeline = self.app.timeline
        if not timeline.points or not table.latest:
            return
        frame = table.latest
        point = timeline.points[-1]
        recent = list(timeline.points)[-60:]
        memory = frame.get("memory") or {}
        cpu = frame.get("cpu") or {}
        system = frame.get("system") or {}
        load = system.get("load")
        readings = {
            "cpu": (percent(point.cpu), f"{len(frame['cores'])} 逻辑 CPU  ·  I/O 等待 {percent(cpu.get('iowait'))}"),
            "memory": (percent(point.memory), f"已用 {size(memory.get('used'), table.binary)} / {size(memory.get('total'), table.binary)}"),
            "disk_write": (speed(point.disk_write, table.binary), f"读取 {speed(point.disk_read, table.binary)}"),
            "net_down": (speed(point.net_down, table.binary, self.app.bits), f"发送 {speed(point.net_up, table.binary, self.app.bits)}"),
            "gpu": (percent(point.gpu), point.sources[2] or "尚无可用设备读数"),
            "cpu_psi": (percent(point.cpu_psi), f"1 分钟负载 {load[0]:.2f}" if load else "负载不可用"),
        }
        for metric, card in self.cards.items():
            series = [None if p.gap else getattr(p, metric) for p in recent]
            if metric in ("disk_write", "net_down"):
                limit = max(1, max((v or 0 for v in series), default=1))
                series = [100*v/limit if v is not None else None for v in series]
            card.update(*readings[metric], series)
        for metric, group in self.rows:
            current = sorted((p for p in frame["processes"] if p[metric] is not None),
                             key=lambda p: (-p[metric],p["pid"]))
            for i, (name, value) in enumerate(group):
                if i < len(current):
                    p = current[i]
                    name.set_text(f"{p['name']}   ·   {p['pid']}")
                    value.set_text(percent(p["cpu"]) if metric == "cpu" else size(p["rss"], table.binary))
                else:
                    name.set_text("—")
                    value.set_text("")
        self.timestamp.set_text(f"{stamp(recent[0].wall_ms)} – {stamp(point.wall_ms)}    ·    {len(frame['processes'])} 个进程")
        alerts = evidence(point)
        self.alert.set_text("    ".join(f"{title}  {reading}" for title, reading, _ in alerts)
                            or "当前采样点没有超过压力阈值的指标")
