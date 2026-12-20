"""An at-a-glance view built from the exact same stream as the live table."""
from devices import speed
from gi.repository import Gtk, Pango
from groups import task_name
from history import evidence
from model import cpu_caption, percent, size, stamp
from widgets import Metric, box, button, label

COLOURS = {
    "cpu": (0.14, 0.43, 0.91), "memory": (0.02, 0.60, 0.47),
    "disk_write": (0.82, 0.42, 0.13), "net_down": (0.37, 0.30, 0.78),
    "gpu": (0.08, 0.54, 0.66), "cpu_psi": (0.80, 0.29, 0.40),
}


class RankedProcess:
    """Keep a pointer press or keyboard focus bound to the displayed instance."""

    def __init__(self, app, position):
        self.app = app
        self.key = None
        self.button = Gtk.Button(sensitive=False)
        self.button.add_css_class("flat")
        self.button.add_css_class("ranked-process")
        self.button.connect("clicked", self.inspect)
        row = box(spacing=9)
        self.button.set_child(row)
        row.append(label(f"{position:02d}", "caption"))
        self.name = label("—", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.value = label("", "cpu-cell", align=1)
        self.arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
        self.arrow.add_css_class("caption")
        for part in (self.name, self.value, self.arrow):
            row.append(part)

    def interacting(self):
        states = self.button.get_state_flags()
        return bool(states & (Gtk.StateFlags.ACTIVE | Gtk.StateFlags.FOCUS_VISIBLE))

    def update(self, key, task, reading):
        if task:
            name = f"{task_name(task)}   ·   {task['pid']}"
        elif key:
            name = self.name.get_text()
        else:
            name = "—"
        if self.key != key or self.name.get_text() != name:
            self.name.set_text(name)
            tip = f"查看进程详情  ·  {name}" if key else None
            self.name.set_tooltip_text(tip)
            self.button.update_property([Gtk.AccessibleProperty.LABEL], [tip or "无读数"])
        self.key = key
        self.button.set_sensitive(task is not None)
        self.arrow.set_visible(task is not None)
        if self.value.get_text() != reading:
            self.value.set_text(reading)

    def inspect(self, *_):
        if self.key and self.button.get_sensitive() and self.app.current_page == "overview":
            self.app.inspect_instance(self.key)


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
        self.rows = {}
        self.order_notes = {}
        self.large = False
        for metric, heading in (("cpu", "占用 CPU 较多"), ("rss", "占用内存较多")):
            pane = box(True, 3, "surface")
            pane.add_css_class("history-panel")
            header = box()
            header.append(label(heading, "section-title", hexpand=True, ellipsize=Pango.EllipsizeMode.END))
            note = self.order_notes[metric] = label("顺序已固定", "caption", visible=False)
            header.append(note)
            header.append(button("查看全部", lambda _, field=metric: self.open_processes(field),
                                 "清除搜索条件并前往进程表。已暂停的排序和刷新保持不变。"))
            pane.append(header)
            self.rows[metric] = [RankedProcess(app, i + 1) for i in range(5)]
            for row in self.rows[metric]:
                pane.append(row.button)
            self.bottom.append(pane)
        self.alert = label("", "muted", wrap=True)
        self.body.append(self.alert)
        self.explanation = label("", "caption", wrap=True)
        self.body.append(self.explanation)

    def resize(self, width, height):
        self.bottom.set_orientation(Gtk.Orientation.VERTICAL if width < 650 else Gtk.Orientation.HORIZONTAL)
        large = width >= 1160 and height >= 890
        if large == self.large:
            return
        self.large = large
        if large:
            self.widget.add_css_class("spacious")
        else:
            self.widget.remove_css_class("spacious")
        for card in self.cards.values():
            card.chart.set_content_height(120 if large else 46)
            card.widget.set_size_request(234, 164 if large else 97)

    def open_processes(self, field):
        app = self.app
        app.search.set_text("")
        if app.table.query:
            app.search_changed(app.search)
        if not app.table.hold_order:
            app.process_view.set_selected(0)
            app.sort.set_selected(0 if field == "cpu" else 1)
        app.open_page("tasks")
        if app.table.hold_order:
            app.notice("排序仍暂停，恢复排序后可切换视图和排序方式。")

    def show_ranking(self, metric, group, table):
        held = any(row.interacting() for row in group)
        self.order_notes[metric].set_visible(held)
        rows = table.leaders(metric, held=[row.key for row in group] if held else None)
        for i, row in enumerate(group):
            if i >= len(rows):
                row.update(None, None, "")
                continue
            key, task, value = rows[i]
            reading = percent(value) if metric == "cpu" else size(value, table.binary)
            row.update(key, task, reading if task else ("已退出或不可见" if key else ""))

    def invalidate(self):
        for group in self.rows.values():
            for row in group:
                row.button.set_sensitive(False)

    def open_history(self, grid, child):
        self.app.history_page.use_archive(None)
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
        system = frame.get("system") or {}
        load = system.get("load")
        readings = {
            "cpu": (percent(point.cpu), cpu_caption(frame)),
            "memory": (percent(point.memory), f"已用 {size(memory.get('used'), table.binary)} / {size(memory.get('total'), table.binary)}"),
            "disk_write": (speed(point.disk_write, table.binary), f"读取 {speed(point.disk_read, table.binary)}"),
            "net_down": (speed(point.net_down, table.binary, self.app.bits), f"发送 {speed(point.net_up, table.binary, self.app.bits)}"),
            "gpu": (percent(point.gpu), point.sources[2] or "尚无可用设备读数"),
            "cpu_psi": (percent(point.cpu_psi), f"1 分钟负载 {load[0]:.2f}" if load else "负载不可用"),
        }
        breaks = {i for i, point in enumerate(recent) if point.gap}
        for metric, card in self.cards.items():
            series = [getattr(p, metric) for p in recent]
            if metric in ("disk_write", "net_down"):
                limit = max(1, max((v or 0 for v in series), default=1))
                series = [100*v/limit if v is not None else None for v in series]
            card.update(*readings[metric], series, breaks=breaks)
        for metric, group in self.rows.items():
            self.show_ranking(metric, group, table)
        if self.app.stream_error:
            self.invalidate()
        scale = "整机 100%" if table.normalized else "单核 100%"
        self.explanation.set_text(f"进程 CPU 按{scale}显示。RSS 包含共享页。缺测显示为横线，图表在采样中断处断开。")
        self.timestamp.set_text(f"{stamp(recent[0].wall_ms)} – {stamp(point.wall_ms)}    ·    {len(frame['processes'])} 个进程")
        alerts = evidence(point, table.binary)
        self.alert.set_text("    ".join(f"{title}  {reading}" for title, reading, _ in alerts)
                            or "当前采样点没有超过压力阈值的指标")
