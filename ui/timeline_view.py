"""Interactive, read-only timeline. No controls from the live process table."""
from devices import speed
from diagnostics import context, missing, observation, quantity, related
from gi.repository import Gtk, Pango
from history import (
    METRICS,
    SENSOR_METRICS,
    TOP,
    aggregate,
    describe,
    events,
    find_consumer,
    matching_consumers,
    select_peak,
)
from model import percent, sample_time, size, stamp
from widgets import box, button, label

# Derived from the retained ranking, not a new field in the archive or system reports.
CHARTS = {**METRICS, "max_task_cpu": ("进程 CPU 最高值", "%")}
MEMORY_CHARTS = ("memory", "mem_psi", "swap_out", "swap_in")
IO_CHARTS = ("disk_read", "disk_write", "io_psi")


def reading(point, metric, binary=True, bits=False):
    value = getattr(point, metric, None)
    if value is None:
        if metric == "cpu" and point.cpu_warning:
            return point.cpu_warning
        return "缺测"
    unit = CHARTS[metric][1]
    if unit in ("°C", "MHz"):
        return quantity(value, unit)
    if unit == "%":
        return percent(value)
    return speed(value, binary, bits and metric in ("net_up", "net_down"))


def task_value(task, metric):
    if metric in MEMORY_CHARTS:
        return task.rss
    if metric == "disk_read":
        return task.read
    if metric == "disk_write":
        return task.write
    if metric == "io_psi":
        return task.io_rate
    return task.cpu


def format_task(task, metric, binary=True):
    value = task_value(task, metric)
    if metric in MEMORY_CHARTS:
        return size(value, binary)
    if metric in IO_CHARTS:
        return speed(value, binary)
    return percent(value)


def rank(tasks, metric):
    def order(task):
        value = task_value(task, metric)
        return value is None, -(value or 0), task.pid
    return sorted(tasks, key=order)


class PressureRow:
    """Keep one button for the lifetime of a visible event."""

    def __init__(self, activate):
        self.widget = box(True, 3)
        head = box()
        self.heading = label("", "section-title", hexpand=True, wrap=True)
        self.button = button("查看峰值", activate)
        head.append(self.heading)
        head.append(self.button)
        self.widget.append(head)
        self.reading = label("", wrap=True)
        self.widget.append(self.reading)
        self.info = label("", "caption", wrap=True)
        self.info.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.widget.append(self.info)
        self.target = None
        self.binary = None

    def update(self, alert, binary):
        heading = f"{alert.title}   ·   {alert.assessment}   ·   {alert.duration}"
        if self.heading.get_text() != heading:
            self.heading.set_text(heading)
        metric = alert.metric
        target = (alert.peak.key, metric)
        if self.target == target and self.binary == binary:
            return
        self.target = target
        self.binary = binary
        when = stamp(alert.peak.measured_at(metric))
        tip = f"转到 {when} 的{CHARTS[metric][0]}并显示同期排行"
        self.button.set_tooltip_text(tip)
        self.button.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"查看峰值，{alert.title}，{tip}"]
        )
        value = observation(alert.title, alert.peak, binary)
        self.reading.set_text(f"{stamp(alert.first.wall_ms)} 起   ·   {when}   {value}")
        details = f"{related(alert.title, alert.peak, binary)}。{alert.context}。"
        if alert.missing:
            details += f"缺测 {alert.missing}。"
        self.info.set_text(details + f"建议{alert.hint}。")


class TimelineView:
    def __init__(self, app):
        self.app = app
        self.ranked_tasks = ()
        self.widget = box(True, 12, "content")
        top = box(spacing=10)
        top.append(label("历史回溯", "title", hexpand=True))
        self.minutes = Gtk.DropDown.new_from_strings(["最近 15 分钟", "最近 30 分钟", "最近 60 分钟"])
        self.minutes.connect("notify::selected", self.change_retention)
        top.append(self.minutes)
        self.follow = button("跟随实时", self.resume, "回到最新采样点")
        top.append(self.follow)
        top.append(button("导出报告", self.export, "导出所选时段，可先在下方设置起点和终点"))
        self.widget.append(top)
        self.archive = None
        self.archive_bar = box(visible=False)
        self.archive_text = label("", "muted", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.earlier = button("上一页", lambda _: self.app.record.read(before=self.archive.first))
        self.later = button("下一页", lambda _: self.app.record.read(after=self.archive.last))
        self.latest = button("最新页", lambda _: self.app.record.read(), "重新读取当前目录的最新一页")
        for item in (self.archive_text, self.earlier, self.later, self.latest):
            self.archive_bar.append(item)
        self.widget.append(self.archive_bar)
        self.archive_note = label("", "caption", wrap=True, visible=False)
        self.widget.append(self.archive_note)
        body = box(True, 12)
        self.body = body
        self.scroll = scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True, child=body)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.widget.append(scroll)
        panel = box(True, 9, "surface")
        panel.add_css_class("history-panel")
        tools = box(spacing=8)
        self.metric = "cpu"
        self.picker = Gtk.DropDown.new_from_strings([v[0] for v in CHARTS.values()])
        self.picker.connect("notify::selected", self.change_metric)
        tools.append(self.picker)
        self.readout = label("", "value", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        tools.append(self.readout)
        tools.append(button("缩小", lambda _: self.zoom(-1), icon="zoom-out-symbolic"))
        tools.append(button("放大", lambda _: self.zoom(1), icon="zoom-in-symbolic"))
        tools.append(button("定位峰值", self.peak))
        panel.append(tools)
        self.chart = Gtk.DrawingArea(content_height=145, hexpand=True)
        self.chart.set_draw_func(self.draw)
        self.chart.set_tooltip_text("拖动选取采样点，滚轮缩放。曲线在缺测处断开。")
        motion = Gtk.GestureDrag()
        motion.connect("drag-begin", self.begin_drag)
        motion.connect("drag-update", self.update_drag)
        self.chart.add_controller(motion)
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self.on_scroll)
        self.chart.add_controller(wheel)
        panel.append(self.chart)
        self.bounds = box()
        self.first = label("", "caption")
        self.last = label("", "caption", 1)
        self.limit = label("", "caption", .5, hexpand=True)
        for item in (self.first, self.limit, self.last):
            self.bounds.append(item)
        panel.append(self.bounds)
        self.cursor = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.cursor.set_draw_value(False)
        self.cursor.set_increments(1, 10)
        self.cursor.connect("value-changed", self.seek)
        self.cursor.set_tooltip_text("在整个记录中移动。左右方向键逐点移动。")
        panel.append(self.cursor)
        self.range_note = label("拖动或使用方向键查看。历史中的进程仅供查看。", "caption", wrap=True)
        panel.append(self.range_note)
        body.append(panel)

        lookup = box()
        self.query = ""
        self.lookup = Gtk.SearchEntry(placeholder_text="查找已记录的进程、应用或 PID", hexpand=True)
        self.lookup.set_tooltip_text("按回车从最新记录向前查找。输入 PID 时只匹配完整数字。")
        self.lookup.connect("activate", self.find_task)
        self.lookup.connect("search-changed", self.clear_query)
        lookup.append(self.lookup)
        lookup.append(button("向前查找", self.find_task))
        body.append(lookup)
        details = self.details = box(spacing=12, homogeneous=True)
        tasks = box(True, 8, "surface")
        tasks.add_css_class("history-panel")
        self.tasks_title = label("当时的主要进程", "section-title", wrap=True)
        tasks.append(self.tasks_title)
        self.match_note = label("", "caption", wrap=True, visible=False)
        tasks.append(self.match_note)
        self.rankings = []
        for _ in range(TOP):
            row = box(spacing=8)
            name = label("", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
            amount = label("", "cpu-cell", align=1)
            row.append(name)
            row.append(amount)
            self.rankings.append((name, amount))
            tasks.append(row)
        details.append(tasks)

        diagnostics = box(True, 8, "surface")
        diagnostics.add_css_class("history-panel")
        diagnostics.append(label("当时的压力信号", "section-title"))
        self.findings = label("", wrap=True)
        self.explanation = label("", "caption", wrap=True)
        diagnostics.append(self.findings)
        diagnostics.append(self.explanation)
        self.mark_start = button("设置起点", self.set_start)
        self.mark_end = button("设置终点", self.set_end)
        controls = box(spacing=6)
        for w in (self.mark_start, self.mark_end, button("清除选区", self.clear_selection)):
            controls.append(w)
        diagnostics.append(controls)
        details.append(diagnostics)
        body.append(details)
        self.events_box = box(True, 6, "surface")
        self.events_box.add_css_class("history-panel")
        bar = box()
        bar.append(label("截至所选时间的压力事件", "section-title", hexpand=True))
        self.older_target = None
        self.older_events = button("更早的事件", self.open_event)
        self.older_events.set_visible(False)
        bar.append(self.older_events)
        self.events_box.append(bar)
        self.events_note = label("", "caption", wrap=True)
        self.events_box.append(self.events_note)
        self.event_rows = {}
        body.append(self.events_box)
        self.foot = label("", "caption", wrap=True)
        body.append(self.foot)
        self.selected = None
        self.marks = [None, None]
        self.zoom_level = 0
        self.drawing = []
        self.points = []
        self.left = 0
        self.index = 0
        self.busy = False
        self.event_range = None
        self.expired = False

    def resize(self, width):
        self.details.set_orientation(Gtk.Orientation.VERTICAL if width < 850 else Gtk.Orientation.HORIZONTAL)
        self.details.set_homogeneous(width >= 850)

    def use_archive(self, page):
        # A saved copy of a live point may have different retained metadata.
        # Retire its buttons even if all the timestamps happen to match.
        for row in self.event_rows.values():
            self.events_box.remove(row.widget)
        self.event_rows.clear()
        self.older_target = None
        self.archive = page
        self.archive_bar.set_visible(page is not None)
        self.minutes.set_visible(page is None)
        self.follow.set_label("返回实时" if page else "跟随实时")
        self.selected = None
        self.marks = [None, None]
        self.zoom_level = 0
        self.expired = False
        self.event_range = None
        self.query = ""
        self.lookup.set_text("")
        self.archive_status()
        if page:
            numbers = str(page.first) if page.first == page.last else f"{page.first} 至 {page.last}"
            self.archive_text.set_text(f"长期记录 · 只读    编号 {numbers}")
            self.archive_text.set_tooltip_text(self.archive_text.get_text())
        self.show()

    def archive_status(self, message="", *, loading=False):
        self.archive_note.set_text(message)
        self.archive_note.set_visible(bool(message and self.archive))
        self.latest.set_sensitive(not loading)
        self.earlier.set_sensitive(bool(self.archive and self.archive.earlier and not loading))
        self.later.set_sensitive(bool(self.archive and self.archive.later and not loading))

    def clear_query(self, *_):
        if self.query and self.lookup.get_text().strip() != self.query:
            self.query = ""
            self.show()

    def find_task(self, *_):
        query = self.lookup.get_text().strip()
        before = self.selected if self.query == query else None
        point = find_consumer(self.points, query, before)
        self.query = query
        if point:
            self.selected = point.key
        self.show()
        if query and not point:
            self.range_note.set_text("保留的记录中没有匹配项。短任务和未进入排行的进程可能未被记录。")

    def export(self, *_):
        from report_view import ReportWindow
        points = self.selection()
        if not points:
            self.range_note.set_text("没有可导出的记录，请检查所选时段")
            return
        if self.app.report_window:
            self.app.report_window.present_for(points, archived=self.archive is not None)
            return
        self.app.report_window = ReportWindow(self.app, points, archived=self.archive is not None)

    def change_retention(self, dropdown, _):
        self.app.timeline.set_minutes((15, 30, 60)[dropdown.get_selected()])
        self.show()

    def change_metric(self, dropdown, _):
        self.metric = tuple(CHARTS)[dropdown.get_selected()]
        self.show()

    def on_scroll(self, controller, dx, dy):
        self.zoom(1 if dy < 0 else -1)
        return True

    def zoom(self, amount):
        self.zoom_level = min(9, max(0, self.zoom_level + amount))
        self.show()

    def seek(self, slider):
        if self.busy or not self.points:
            return
        self.choose_index(round(slider.get_value()))

    def choose_index(self, index):
        if self.points:
            self.selected = self.points[min(max(0, index), len(self.points)-1)].key
            self.show()

    def begin_drag(self, gesture, x, y):
        self.drag_origin = x
        self.drag_left, self.drag_count = self.left, len(self.drawing)
        self.on_drag(x)

    def update_drag(self, gesture, dx, dy):
        self.on_drag(self.drag_origin + dx)

    def on_drag(self, x):
        ratio = min(1, max(0, x / max(1, self.chart.get_width())))
        self.choose_index(self.drag_left + round(ratio * max(0, self.drag_count - 1)))

    def resume(self, *_):
        if self.archive:
            self.use_archive(None)
            return
        self.selected = None
        self.expired = False
        self.show()

    def peak(self, *_):
        point = select_peak(self.selection(), self.metric)
        if point:
            self.selected = point.key
            self.show()
        else:
            self.range_note.set_text("选定时段没有该指标的有效样本")

    def set_start(self, *_):
        self.mark(0)

    def set_end(self, *_):
        self.mark(1)

    def mark(self, index):
        if self.points:
            self.marks[index] = self.points[self.index].key
            self.show()

    def clear_selection(self, *_):
        self.marks = [None, None]
        self.show()

    def selection_bounds(self):
        """Inclusive indices in recording order, independent of zoom or clock changes."""
        if not self.points:
            return None
        if not any(self.marks):
            return 0, len(self.points) - 1
        indexes = {p.key: i for i, p in enumerate(self.points)}
        if any(mark is not None and mark not in indexes for mark in self.marks):
            return None
        start = indexes.get(self.marks[0], 0)
        end = indexes.get(self.marks[1], len(self.points)-1)
        return min(start, end), max(start, end)

    def selection(self):
        bounds = self.selection_bounds()
        if bounds is None:
            return []
        start, end = bounds
        return self.points[start:end + 1]

    def show(self):
        self.points = list(self.archive.points if self.archive else self.app.timeline.points)
        self.left = 0
        self.cursor.set_sensitive(bool(self.points))
        self.mark_start.set_sensitive(bool(self.points))
        self.mark_end.set_sensitive(bool(self.points))
        if not self.points:
            self.drawing = []
            self.ranked_tasks = ()
            self.event_range = None
            self.index = 0
            self.follow.set_sensitive(self.archive is not None)
            self.foot.set_text("")
            self.match_note.set_visible(False)
            self.match_note.set_text("")
            self.chart.queue_draw()
            for value in (self.readout, self.first, self.last, self.limit, self.findings,
                          self.explanation, self.tasks_title):
                value.set_text("")
            for name, amount in self.rankings:
                name.set_text("")
                name.set_tooltip_text(None)
                amount.set_text("")
            self.event_list()
            self.range_note.set_text("未记录此时段。开始采样后才会出现数据。")
            return
        n = len(self.points)
        self.index = n - 1
        if self.selected is not None:
            self.index = next((i for i, p in enumerate(self.points) if p.key == self.selected), -1)
            if self.index == -1:
                self.index = 0
                self.expired = True
            else:
                self.expired = False
        extent = min(n, max(8, n // 2 ** self.zoom_level))
        self.left = min(n - extent, max(0, self.index - extent // 2))
        self.drawing = self.points[self.left:self.left + extent]
        current = self.points[self.index]
        self.busy = True
        self.cursor.set_range(0, max(1, n-1))
        self.cursor.set_value(self.index)
        self.busy = False
        self.follow.set_sensitive(self.selected is not None or self.archive is not None)
        binary, bits = self.app.table.binary, self.app.bits
        value = reading(current, self.metric, binary, bits)
        self.readout.set_text(f"{stamp(current.measured_at(self.metric))}   {value}")
        self.first.set_text(stamp(self.drawing[0].wall_ms))
        self.last.set_text(stamp(self.drawing[-1].wall_ms))
        points = self.selection()
        scope = "选区" if any(self.marks) else ("本页" if self.archive else "记录")
        peak = select_peak(points, self.metric)
        if peak:
            value = reading(peak, self.metric, binary, bits)
            self.limit.set_text(f"{scope}峰值 {value}  ·  {stamp(peak.measured_at(self.metric))}")
        elif points:
            self.limit.set_text(f"{scope}没有有效采样")
        else:
            self.limit.set_text("选区已超出保留范围")
        if self.expired:
            note = "原采样点已超出保留范围，当前显示最早的可用记录"
        elif not points:
            note = "选区已超出保留范围，请重新选择"
        elif any(self.marks):
            note = (f"选区 {sample_time(points[0].wall_ms)} 至 {sample_time(points[-1].wall_ms)}，"
                    f"共 {len(points)} 个采样点")
        else:
            note = "暂停回看，采样仍在继续" if self.selected else "跟随实时。拖动曲线或使用方向键回看。"
        if self.archive and not any(self.marks):
            note = f"当前页共 {n} 点。查找、选区及导出仅针对本页。"
        if self.archive or self.selected:
            note = f"当前点 {sample_time(current.wall_ms)}  ·  {note}"
        self.range_note.set_text(note + (f"  ·  {current.gap}" if current.gap else ""))
        self.chart.queue_draw()
        self.fill_details(current)
        bounds = (self.points[0].key, current.key, self.index, binary)
        if bounds != self.event_range:
            self.event_list()
            self.event_range = bounds
        self.foot.set_text(f"仅记录启用期间的采样。每项保留前 {TOP} 名、固定关注项及最多 16 个已识别的 Gallery 进程。"
                           f"共 {n} 点，{sum(bool(p.gap) for p in self.points)} 次中断。历史只读，未记录的时段无法恢复。")

    def fill_details(self, current):
        tasks = matching_consumers(current, self.query) if self.query else current.tasks
        self.ranked_tasks = rank(tasks, self.metric)[:TOP]
        if self.metric in MEMORY_CHARTS:
            title = "同期进程 RSS 排行"
        elif self.metric in IO_CHARTS:
            title = {"disk_read": "同期读取排行", "disk_write": "同期写入排行", "io_psi": "同期读写合计排行"}[self.metric]
        else:
            title = "同期进程 CPU 排行（单核 100%）"
        self.tasks_title.set_text(title)
        note = f"此时匹配 {len(tasks)} 项" if self.query else ""
        if note and len(tasks) > TOP:
            note += f" · 显示前 {TOP} 名"
        self.match_note.set_text(note)
        self.match_note.set_visible(bool(note))
        for index, (name, amount) in enumerate(self.rankings):
            if index >= len(self.ranked_tasks):
                name.set_text("")
                name.set_tooltip_text(None)
                amount.set_text("")
                continue
            amount.set_text(format_task(self.ranked_tasks[index], self.metric, self.app.table.binary))
        self.refresh_presence()
        self.findings.set_text(describe(current, self.app.table.binary))
        absent = missing(current)
        resolution = f"{current.window_ms / 1000:.2f} 秒" if current.window_ms else "建立基线"
        note = f"{context(current)}。采样窗口 {resolution}。同期出现不证明因果，短于窗口的峰值可能漏采。"
        if self.metric in SENSOR_METRICS:
            note += " 传感器按独立周期更新，连续点可能来自同一读数。"
        elif self.metric == "max_task_cpu":
            note += " 每个采样点取已记录进程中的最高值。多线程可超过 100%，各点可能来自不同进程。"
        if absent:
            note += "  缺测 " + absent
        self.explanation.set_text(note)

    def refresh_presence(self):
        """Update only presence labels. Archived readings and the cursor stay fixed."""
        if not self.ranked_tasks:
            return
        current = self.points[self.index]
        live = self.app.table.latest_processes() if self.app.samples_current() else None
        for task, (name, _) in zip(self.ranked_tasks, self.rankings, strict=False):
            if live is None:
                suffix = " · 当前状态未知"
            else:
                suffix = "" if task.key(current.boot) in live else " · 已退出或不可见"
            text = f"{task.name}  ·  {task.pid}{suffix}"
            if name.get_text() != text:
                name.set_text(text)
            tip = f"{task.name}  ·  PID {task.pid}  ·  启动标识 {task.start} ticks{suffix}"
            if name.get_tooltip_text() != tip:
                name.set_tooltip_text(tip)

    def open_event(self, trigger):
        if trigger is self.older_events:
            if self.older_target is not None:
                self.jump_to(self.older_target)
            return
        # A queued activation can arrive after the row has left the list.
        for row in self.event_rows.values():
            if row.button is trigger:
                self.jump_to(*row.target)
                return

    def event_list(self):
        alerts = events(self.points[: self.index + 1], limit=6)
        self.older_target = alerts.pop(0).first.key if len(alerts) > 5 else None
        older = self.older_target is not None
        lost_focus = self.older_events.has_focus() and not older
        self.older_events.set_visible(older)
        note = (
            "按发生时间倒序列出最多五项。峰值按该类事件的主要指标定位。"
            "仅凭这些信号无法确认卡顿原因。"
            if alerts
            else "暂未检测到超过阈值的记录"
        )
        if self.events_note.get_text() != note:
            self.events_note.set_text(note)

        # A rising peak changes the destination, not the event's identity.
        # Never recycle a focused row for another event at the same position.
        visible = {(alert.title, alert.first.key): alert for alert in reversed(alerts)}
        for identity in self.event_rows.keys() - visible.keys():
            retired = self.event_rows.pop(identity)
            lost_focus |= retired.button.has_focus()
            self.events_box.remove(retired.widget)
        previous = self.events_note
        for identity, alert in visible.items():
            row = self.event_rows.get(identity)
            if row is None:
                row = self.event_rows[identity] = PressureRow(self.open_event)
                self.events_box.insert_child_after(row.widget, previous)
            elif row.widget.get_prev_sibling() is not previous:
                self.events_box.reorder_child_after(row.widget, previous)
            row.update(alert, self.app.table.binary)
            previous = row.widget
        if lost_focus:
            (self.older_events if older else self.cursor).grab_focus()

    def jump_to(self, key, metric=None):
        self.selected = key
        if metric is None:
            self.show()
            return
        self.query = ""
        self.lookup.set_text("")
        if self.metric == metric:
            self.show()
        else:
            self.picker.set_selected(tuple(CHARTS).index(metric))
        self.cursor.grab_focus()
        self.scroll.get_vadjustment().set_value(0)

    def draw(self, area, ctx, width, height):
        points = self.drawing
        if not points:
            return
        colour = (0.32, 0.63, 1.0) if self.app.dark else (0.10, 0.38, 0.82)
        for i in range(5):
            y = 6 + i * (height - 12) / 4
            ctx.set_source_rgba(*colour, 0.12)
            ctx.set_line_width(1)
            ctx.move_to(0, y)
            ctx.line_to(width, y)
            ctx.stroke()
        values = [getattr(p, self.metric) for p in points]
        low = min(0, min((v for v in values if v is not None), default=0))
        limit = max(1, max((v or 0 for v in values), default=1) * 1.08)
        if CHARTS[self.metric][1] == "%":
            limit = max(100, limit) if self.metric == "max_task_cpu" else 100
        scale = (width - 2) / max(1, len(points)-1)
        positions = {p.key: 1 + i*scale for i, p in enumerate(points)}
        if any(self.marks) and (bounds := self.selection_bounds()) is not None:
            start, end = bounds
            first = max(0, start - self.left)
            last = min(len(points) - 1, end - self.left)
            if first <= last:
                # Include one pixel on either side, even for a one-point range.
                left, right = first * scale, 2 + last * scale
                ctx.set_source_rgba(*colour, .10)
                ctx.rectangle(left, 0, right - left, height)
                ctx.fill()
        def y_coord(value):
            return height - 6 - (height - 12) * min(1, max(0, (value - low) / (limit - low)))
        ctx.set_source_rgb(*colour)
        ctx.set_line_width(2)
        ctx.set_line_join(1)
        ctx.set_line_cap(1)
        active = False
        focus = self.points[self.index]
        for p in aggregate(points, max(10, width), self.metric, focus=focus):
            value = getattr(p, self.metric)
            if p.gap or value is None:
                active = False
            if value is None:
                continue
            x, y = positions[p.key], y_coord(value)
            if not active:
                ctx.move_to(x, y)
                active = True
            # The round cap of a zero-length segment keeps a lone sample visible.
            ctx.line_to(x, y)
        ctx.stroke()
        x = positions[focus.key]
        ctx.set_source_rgba(*colour, 0.65)
        ctx.set_line_width(1.5)
        ctx.move_to(x, 1)
        ctx.line_to(x, height)
        ctx.stroke()
        if (v := getattr(focus, self.metric)) is not None:
            ctx.arc(x, y_coord(v), 4.5, 0, 6.284)
            ctx.set_source_rgb(*colour)
            ctx.fill()
