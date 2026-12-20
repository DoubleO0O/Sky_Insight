"""Read-only hardware and interface views. Rendering never opens system files."""

import devices
from gi.repository import GLib, Gtk, Pango
from model import percent
from probe import INTERVAL
from widgets import box, label

TABS = ("处理器与内存", "图形处理器", "磁盘", "网络", "传感器与电池")
POLICIES = ("节能", "均衡", "完整监控", "关闭 GPU")
HELP = (
    "对照 /proc/stat 的时间增量与单调时钟。计时差超过预计值的 10% 且超过 8 ticks 时，略过该窗口的利用率。",
    (
        "总览显示可读取的最高设备占用。均衡模式会略过可能唤醒设备或延后休眠的读数。"
        "完整监控会调用厂商工具并读取同用户 DRM 客户端，可能缩短续航。"
    ),
    "只将整盘计入总览。分区和映射可能重复记账，未完成的 I/O 与缓存写入也会造成差异。",
    "总览仅合计设备接口，避免重复计算虚拟流量。接口类型未确认时暂停合计。共享连接无法可靠分摊给单个进程。",
    "仅显示当前驱动公开的读数。缺少传感器与真实零值不同。设备策略不会被更改。",
)


class Sections:
    """Update existing widgets in place so reading and scrolling stay stable."""

    def __init__(self):
        self.widget = box(True, 12)
        self.layout = None
        self.cells = []

    def update(self, sections):
        spec = tuple((title, len(rows)) for title, rows in sections)
        if spec != self.layout:
            while child := self.widget.get_first_child():
                self.widget.remove(child)
            self.layout = spec
            self.cells.clear()
            for title, rows in sections:
                section = box(True, 10, "surface")
                section.add_css_class("history-panel")
                section.append(label(title, "section-title", wrap=True))
                grid = Gtk.Grid(column_spacing=14, row_spacing=9, column_homogeneous=False)
                section.append(grid)
                for index in range(len(rows)):
                    for col, style in enumerate(("muted", "cpu-cell", "caption")):
                        cell = label(
                            "",
                            style,
                            hexpand=True,
                            max_width_chars=(18, 30, 36)[col],
                            ellipsize=Pango.EllipsizeMode.END,
                            selectable=True,
                        )
                        grid.attach(cell, col, index, 1, 1)
                        self.cells.append(cell)
                self.widget.append(section)
        values = (value for _, rows in sections for row in rows for value in row)
        for cell, value in zip(self.cells, values, strict=True):
            if cell.get_text() != value:
                cell.set_text(value)
                cell.set_tooltip_text(value)


class DeviceView:
    def __init__(self, app):
        self.app = app
        self.widget = box(True, 12, "content")
        header = box()
        header.append(label("硬件与网络", "title", hexpand=True))
        self.freshness = label("", "caption")
        header.append(self.freshness)
        self.widget.append(header)
        bar = box()
        self.tabs = Gtk.DropDown.new_from_strings(TABS)
        bar.append(self.tabs)
        bar.append(label("GPU 策略", "muted", hexpand=True, align=1))
        self.mode = Gtk.DropDown.new_from_strings(POLICIES)
        self.mode.set_selected(1)
        self.mode.set_tooltip_text(HELP[1])
        bar.append(self.mode)
        self.widget.append(bar)
        self.note = label("", "caption", wrap=True)
        self.widget.append(self.note)
        self.body = box(True, 12)
        self.scroll = Gtk.ScrolledWindow(child=self.body, vexpand=True)
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.widget.append(self.scroll)
        self.groups = Sections()
        self.body.append(self.groups.widget)
        self.placeholder = label("", "muted", align=0.5, wrap=True)
        self.body.append(self.placeholder)
        self.cores = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            homogeneous=True,
            min_children_per_line=1,
            max_children_per_line=8,
            column_spacing=6,
            row_spacing=6,
        )
        self.body.append(self.cores)
        self.cpu_cells = {}
        self.footer = label("", "caption", wrap=True)
        self.widget.append(self.footer)
        self.mode.set_sensitive(self.app.probe is not None)
        self.mode.connect("notify::selected", self.configure)
        self.tabs.connect("notify::selected", self.changed)

    def changed(self, *_):
        self.show()
        self.scroll.get_vadjustment().set_value(0)

    def configure(self, selector, *_):
        mode = tuple(INTERVAL)[selector.get_selected()]
        if mode == "full":
            dialog = Gtk.AlertDialog(
                message="启用完整监控？",
                detail="厂商工具和显卡计数器可能唤醒休眠中的独显，并增加耗电。仅在本次运行启用。",
            )
            dialog.set_buttons(["取消", "启用完整监控"])
            dialog.set_cancel_button(0)
            dialog.set_default_button(0)

            def confirm(source, result):
                try:
                    approved = source.choose_finish(result) == 1
                except GLib.Error:
                    approved = False
                if not self.app.probe:
                    return
                if approved:
                    self.app.probe.configure("full")
                    self.show()
                else:
                    selector.set_selected(tuple(INTERVAL).index(self.app.probe.mode))

            dialog.choose(self.app.window, None, confirm)
            return
        self.app.probe.configure(mode)
        self.show()

    def show_cores(self, frame, hw):
        cores = frame["cores"]
        order = sorted(cores, key=lambda k: int(k[3:]))
        if list(self.cpu_cells) != order:
            while child := self.cores.get_first_child():
                self.cores.remove(child)
            self.cpu_cells.clear()
            for name in order:
                tile = box(True, 3, "metric")
                row = box(spacing=10)
                row.append(label("CPU " + name[3:], "muted", hexpand=True))
                status = label("", "cpu-cell")
                row.append(status)
                tile.append(row)
                bar = Gtk.ProgressBar(hexpand=True)
                tile.append(bar)
                frequency = label("", "caption")
                tile.append(frequency)
                self.cores.append(tile)
                self.cpu_cells[name] = status, bar, frequency
        for name, (status, bar, frequency) in self.cpu_cells.items():
            usage = cores[name] or {}
            value = usage.get("busy")
            anomaly = value is None and usage.get("expected_ticks") is not None
            status.set_text("计时异常" if anomaly else percent(value))
            bar.set_fraction(max(0, min(1, (value or 0) / 100)))
            bar.set_visible(value is not None)
            freq = hw.get("frequencies", {}).get(name)
            frequency.set_text(devices.quantity(freq, "MHz", 0) if freq is not None else "频率不可用")

    def show(self):
        frame = self.app.table.latest
        if not frame or not self.app.probe:
            return
        hw = self.app.probe.snapshot()
        binary = self.app.table.binary
        system = frame.get("system") or {}
        selected = self.tabs.get_selected()
        self.note.set_text(HELP[selected])
        self.freshness.set_text(devices.freshness(hw))
        self.cores.set_visible(selected == 0)
        if selected == 0:
            sections = devices.processor(frame, binary)
            self.show_cores(frame, hw)
        elif selected == 1:
            sections = devices.graphics(hw, binary, frame["processes"])
        elif selected == 2:
            sections = devices.storage(system, hw, binary)
        elif selected == 3:
            sections = devices.network(system, binary, self.app.bits)
        else:
            sections = devices.sensors(hw)
        sections = list(sections)
        self.groups.update(sections)
        self.placeholder.set_visible(not sections and selected != 0)
        self.placeholder.set_text(
            hw["gpu_state"] if selected == 1 else hw.get("error") or "当前环境未提供可读数据"
        )
        self.footer.set_text(
            f"传感器间隔 {INTERVAL[hw['mode']]} 秒   ·   {hw['gpu_state']}   ·   横线表示未取得读数"
        )
