"""Sky Insight's native GTK4 shell."""
import argparse
import os
import sys
from functools import cached_property
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = (HERE / "package-version").read_text().strip() if (HERE / "package-version").is_file() else "0.1.0"

if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        print(f"Sky Insight {VERSION}")
        raise SystemExit(0)
    if sys.argv[1:] not in (["-h"], ["--help"]):
        from session_user import require_session_user

        require_session_user()

# Session commands also work on a minimal desktop without a display server.
if __name__ == "__main__" and sys.argv[1:] == ["--login"]:
    from resident import main as login_main
    raise SystemExit(login_main(login=True))
if __name__ == "__main__" and sys.argv[1:] in (["--background-status"], ["--stop-background"], ["--sampling-status"]):
    from background import remote
    raise SystemExit(remote(sys.argv[1] == "--stop-background", sampling=sys.argv[1] == "--sampling-status"))

# Avoid creating a GPU rendering context for the process table.
os.environ.setdefault("GSK_RENDERER", "cairo")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from controls import ProcessControls
from feed import Feed, boot_ms, fresh
from gi.repository import Gdk, Gio, GLib, Gtk, Pango
from model import RETIRED_LIMIT, SORTS, ProcessTable, cpu_caption, percent, size, stamp
from widgets import Grid, Metric, box, button, label
from writes import PendingWrites


class Monitor(Gtk.Application):
    def __init__(self, emergency=False, *, restored=None):
        app_id = "io.github.DoubleO0O.SkyInsight"
        flags = Gio.ApplicationFlags.FLAGS_NONE
        if emergency:
            app_id += ".Emergency"
            flags = Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=app_id, flags=flags)
        self.emergency = emergency
        self.restored = restored
        self.keep = restored is not None and not emergency
        self.transferring = False
        self.transfer = None
        self.window = None
        self.feed = None
        self.stream_error = None
        self.restarting = False
        self.last_sample = None
        self.first_search = None
        self.watch_source = None
        self.table = ProcessTable()
        self.current_page = "tasks" if emergency else "overview"
        self.bits = False
        self.timeline = None
        self.probe = None
        self.inspector = None
        self.owners = None
        self.report_window = None
        self.dark = False
        self.provider = Gtk.CssProvider()

    def do_activate(self):
        if self.window:
            self.window.present()
            return
        self.window = Gtk.ApplicationWindow(application=self, title="天空洞察 · Sky Insight",
                                            default_width=1080, default_height=690)
        if self.emergency:
            self.window.set_title("应急进程表 · Sky Insight")
            self.window.set_default_size(940, 560)
        self.window.add_css_class("insight")
        self.window.set_icon_name("io.github.DoubleO0O.SkyInsight")
        self.window.connect("close-request", self.on_close)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.dark = Gtk.Settings.get_default().get_property("gtk-application-prefer-dark-theme")
        self.theme()
        self.writes = PendingWrites(self)
        self.header()
        self.layout()
        if not self.emergency:
            from preferences import DisplaySettings
            self.display_settings = DisplaySettings(self, self.option_choices)
        self.shortcuts()
        self.window.connect("map", self.watch_size)
        self.window.present()
        if self.emergency:
            self.search.grab_focus()
        self.watch_source = GLib.timeout_add(500, self.watch_feed)
        try:
            self.start_feed()
        except (OSError, RuntimeError, MemoryError):
            self.error("无法启动采集器，请检查可用资源和安装")
        if not self.emergency:
            from threading import Thread
            try:
                Thread(target=self.read_settings, name="sky-settings", daemon=True).start()
            except (OSError, RuntimeError, MemoryError):
                # Keep the live feed and leave unread preferences untouched.
                self.display_settings.loaded(None)

    def start_feed(self, *, retry=False):
        self.feed = Feed(self.receive, emergency=self.emergency)
        if self.emergency:
            return
        from probe import INTERVAL, Probe
        if not self.probe:
            try:
                self.probe = Probe(self.restored.mode if self.restored else "balanced")
            except (OSError, RuntimeError, MemoryError):
                self.feed.close()
                raise
            if "devices" in vars(self):
                self.devices.mode.set_sensitive(True)
        if retry:
            self.feed.send(f"interval {self.timeline.expected_ms}")
        if self.restored:
            from memory_session import INTERVALS
            self.table.pins = self.restored.pins
            self.devices.mode.set_selected(tuple(INTERVAL).index(self.restored.mode))
            self.record.interval.set_selected(INTERVALS.index(self.timeline.expected_ms))
            self.history_page.minutes.set_selected((15, 30, 60).index(self.timeline.minutes))
            self.restored = None
            self.open_page("history")

    def theme(self, widget=None):
        if widget is not None:
            self.dark = not self.dark
        css = (HERE / "style.css").read_text(encoding="utf-8")
        if self.dark:
            css += (HERE / "dark.css").read_text(encoding="utf-8")
        self.provider.load_from_string(css)
        if widget:
            widget.set_icon_name("weather-clear-symbolic" if self.dark else "weather-clear-night-symbolic")

    def header(self):
        head = Gtk.HeaderBar()
        brand = box(spacing=9)
        brand.append(Gtk.Image.new_from_file(str(HERE / "sky-insight.svg")))
        brand.append(label("天空洞察", "brand"))
        head.pack_start(brand)
        head.set_title_widget(label(""))
        self.status = label("正在读取系统数据…", "live", ellipsize=Pango.EllipsizeMode.END)
        head.pack_start(self.status)
        if not self.emergency:
            self.background_indicator = button("后台已允许", lambda _: self.open_page("record"),
                                               "关闭窗口后继续内存记录。Ctrl+Q 完全退出。")
            self.background_indicator.set_visible(False)
            head.pack_start(self.background_indicator)
            self.record_indicator = button("长期记录", lambda _: self.open_page("record"))
            self.record_indicator.set_visible(False)
            head.pack_start(self.record_indicator)
        icon = "weather-clear-symbolic" if self.dark else "weather-clear-night-symbolic"
        self.theme_button = button("切换深浅色", self.theme, icon=icon)
        head.pack_end(self.theme_button)
        self.options_button = self.options()
        head.pack_end(self.options_button)
        self.window.set_titlebar(head)

    def options(self):
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="显示设置")
        pop = Gtk.Popover()
        choices = self.option_choices = box(True, css="options")
        self.format_checks = {}
        self.column_checks = {}
        choices.append(label("数据口径", "muted"))
        for text, prop, enabled in [("CPU 按整机归一化", "normalized", False),
                                    ("容量和字节速率使用二进制单位", "binary", True),
                                    ("网络速率使用 bit/s", "bits", False)]:
            check = Gtk.CheckButton(label=text, active=enabled)
            check.connect("toggled", self.set_format, prop)
            self.format_checks[prop] = check
            choices.append(check)
        choices.append(Gtk.Separator())
        choices.append(label("进程表显示列", "muted"))
        columns = Gtk.Grid(column_spacing=12, row_spacing=5, column_homogeneous=True)
        choices.append(columns)
        for i, (name, _, _) in enumerate(Grid.COLUMNS):
            if i == 0:
                continue
            check = Gtk.CheckButton(label=name, active=i < 7)
            check.connect("toggled", self.toggle_column, i)
            self.column_checks[i] = check
            columns.attach(check, (i - 1) % 2, (i - 1) // 2, 1, 1)
        scroll = Gtk.ScrolledWindow(child=choices, propagate_natural_height=True, max_content_height=440)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        pop.set_child(scroll)
        menu.set_popover(pop)
        return menu

    def toggle_column(self, widget, index):
        self.grid.columns[index].set_visible(widget.get_active())

    def set_format(self, widget, prop):
        setattr(self if prop == "bits" else self.table, prop, widget.get_active())
        if prop in ("binary", "bits"):
            if "dashboard" in vars(self):
                self.dashboard.refresh(force=True)
            if self.current_page == "history":
                self.history_page.show()
            elif self.current_page == "links":
                self.links.update()
            elif self.current_page == "record":
                self.record.refresh()
        self.render()

    def layout(self):
        self.content = box(True, spacing=12, css="content")
        if self.emergency:
            self.window.set_child(self.content)
        else:
            self.build_navigation()
        title = box(spacing=12)
        title.append(label("应急进程表" if self.emergency else "应用与进程", "title", hexpand=True))
        self.hold_sort = button("暂停排序", self.hold_changed, f"固定各行位置，继续刷新数值。额外保留最近 {RETIRED_LIMIT} 个已退出进程，选中和固定项另行保留。  Ctrl+L", toggle=True)
        self.freeze = button("暂停刷新", self.freeze_changed, "冻结当前显示，继续采样  Ctrl+P", toggle=True)
        title.append(self.hold_sort)
        title.append(self.freeze)
        title.append(button("手动刷新", self.refresh, "前进一步  F5", icon="view-refresh-symbolic"))
        self.content.append(title)

        if not self.emergency:
            self.metrics = box(spacing=12, homogeneous=True)
            self.cpu = Metric("处理器  CPU", (0.14, 0.43, 0.91), "整机忙碌时间，不计 idle 与 iowait。曲线显示最近 60 次刷新。")
            self.memory = Metric("物理内存", (0.04, 0.65, 0.54), "已用 = MemTotal − MemAvailable。进程 RSS 含共享页，不能直接相加。")
            self.metrics.append(self.cpu.widget)
            self.metrics.append(self.memory.widget)
            self.content.append(self.metrics)

        tools = box(spacing=10)
        if not self.emergency:
            self.process_view = Gtk.DropDown.new_from_strings(["进程", "应用分组", "父子树"])
            self.process_view.set_tooltip_text("按系统应用实例或父子关系查看。双击分组或按回车折叠成员。")
            self.process_view.connect("notify::selected", self.change_process_view)
            tools.append(self.process_view)
        self.search = Gtk.SearchEntry(placeholder_text="搜索进程名称或 PID    Ctrl+F", hexpand=True)
        self.search.set_tooltip_text("可组合使用名称、pid:123、uid:1000 或 state:R")
        self.search.set_search_delay(70)
        self.search.connect("changed", self.abandon_first_search)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", self.abandon_first_search)
        self.search.add_controller(focus)
        self.search.connect("search-changed", self.search_changed)
        self.search.connect("activate", self.pick_first)
        self.search.connect("stop-search", lambda w: w.set_text(""))
        tools.append(self.search)
        if not self.emergency:
            tools.append(button("查找文件占用者", self.find_owners, icon="folder-saved-search-symbolic"))
        self.sort_label = label("排序", "muted")
        tools.append(self.sort_label)
        self.sort = Gtk.DropDown.new_from_strings(["CPU 占用", "常驻内存", "PID", "进程名称", "线程数", "启动时间"])
        if not self.emergency:
            self.sort.set_tooltip_text("应用按可见成员的 CPU 合计、线程总数或应用名排序。常驻内存、PID 和启动时间取组内排在首位的进程。")
        self.sort.connect("notify::selected", self.sort_changed)
        tools.append(self.sort)
        self.content.append(tools)

        self.grid = Grid(self.selected)
        self.grid.view.connect("activate", self.activate_row)
        self.overlay = Gtk.Overlay(child=self.grid.widget, vexpand=True)
        self.empty = label("正在读取进程…", "muted", align=0.5, can_target=False)
        self.overlay.add_overlay(self.empty)
        self.content.append(self.overlay)

        actions = box(spacing=10, css="surface")
        actions.add_css_class("selection")
        self.info = label("选择一行可锁定位置或固定关注", "muted", hexpand=True,
                          ellipsize=Pango.EllipsizeMode.END)
        actions.append(self.info)
        if not self.emergency:
            self.inspect = button("详情", self.inspect_selected, "查看所选实例的内存、文件与连接  Ctrl+I")
            actions.append(self.inspect)
        self.lock = button("锁定位置", self.toggle_lock, "固定选中行，其他进程继续排序  Ctrl+K")
        self.pin = button("固定关注", self.toggle_pin, "把进程置顶  Ctrl+D")
        actions.append(self.lock)
        actions.append(self.pin)
        self.controls = ProcessControls(self)
        actions.append(self.controls.menu)
        self.content.append(actions)
        self.message = label('', 'warning', visible=False, wrap=True)
        self.content.append(self.message)
        self.notice_source = None
        self.footer = label("", "caption", ellipsize=Pango.EllipsizeMode.END)
        self.content.append(self.footer)
        self.selection_controls()

    @cached_property
    def history_page(self):
        from timeline_view import TimelineView
        return TimelineView(self)

    @cached_property
    def devices(self):
        from device_view import DeviceView
        return DeviceView(self)

    @cached_property
    def management(self):
        from management import Management
        return Management(self)

    @cached_property
    def dashboard(self):
        from dashboard import Dashboard
        return Dashboard(self)

    @cached_property
    def links(self):
        from partner_view import DesktopLinks
        return DesktopLinks(self)

    def read_settings(self):
        from layouts import LayoutError, LayoutFile
        self.display_settings.load()
        try:
            data = LayoutFile().load()
        except (OSError, LayoutError):
            # Opening the editor will show the error and preserve the file.
            return
        if data["restore"] and data["windows"]:
            GLib.idle_add(self.restore_screens)

    def restore_screens(self):
        if self.window and not self.transferring:
            # The editor revalidates the file before restoring any windows.
            self.ensure_page("dashboard")
        return GLib.SOURCE_REMOVE

    def build_navigation(self):
        from history import METRICS, Timeline
        from overview import Overview
        from record_view import RecordView
        self.history_metrics = METRICS
        self.timeline = self.restored.line if self.restored else Timeline()
        self.overview = Overview(self)
        self.record = RecordView(self)
        self.stack = Gtk.Stack(vexpand=True, hexpand=True, hhomogeneous=False, vhomogeneous=False)
        self.nav = box(True, 5, "sidebar")
        self.nav_buttons = {}
        self.nav_labels = []
        self.shell = box(spacing=0)
        self.shell.append(self.nav)
        self.shell.append(self.stack)
        self.window.set_child(self.shell)
        self.add_page("overview", "系统总览", "view-grid-symbolic", self.overview.widget)
        self.add_page("tasks", "应用与进程", "view-list-symbolic", self.content)
        self.add_page("history", "历史回溯", "document-open-recent-symbolic")
        self.add_page("devices", "硬件与网络", "computer-symbolic")
        self.add_page("management", "服务与启动", "system-run-symbolic")
        self.add_page("record", "采样与记录", "document-save-symbolic", self.record.widget)
        self.add_page("dashboard", "监控屏", "video-display-symbolic")
        self.add_page("links", "Sky 联动", "network-workgroup-symbolic")
        self.nav.append(box(vexpand=True))
        self.nav_time = label("本地采样", "caption", align=.5)
        self.nav.append(self.nav_time)
        self.nav_labels.append(self.nav_time)
        self.nav_buttons["overview"].set_active(True)

    def watch_size(self, window):
        surface = window.get_surface()
        if getattr(self, "watched_surface", None) is not surface:
            self.watched_surface = surface
            surface.connect("notify::width", self.resize_navigation)
            surface.connect("notify::height", self.resize_navigation)
        self.resize_navigation()

    def resize_navigation(self, *_):
        if not self.window:
            return
        surface = self.window.get_surface()
        width = surface.get_width() if surface else self.window.get_width()
        if width <= 0:
            return
        compact = width < 790
        if compact:
            self.window.add_css_class("compact")
        else:
            self.window.remove_css_class("compact")
        self.sort_label.set_visible(not compact)
        if self.emergency:
            return
        narrow = width < 980
        for text in self.nav_labels:
            text.set_visible(not narrow)
        for metric in (self.cpu, self.memory):
            metric.note.set_visible(width >= 640)
        self.overview.resize(width, surface.get_height() if surface else self.window.get_height())
        if "history_page" in vars(self):
            self.history_page.resize(width)

    def ensure_page(self, name):
        if self.stack.get_child_by_name(name) is None:
            # Navigation has already checked the name against the sidebar.
            panel = self.history_page if name == "history" else getattr(self, name)
            self.stack.add_named(panel.widget, name)
            self.resize_navigation()

    def add_page(self, name, text, icon, page=None):
        if page is not None:
            self.stack.add_named(page, name)
        item = Gtk.ToggleButton(tooltip_text=text)
        if self.nav_buttons:
            item.set_group(next(iter(self.nav_buttons.values())))
        content = box(spacing=11)
        content.append(Gtk.Image.new_from_icon_name(icon))
        title = label(text)
        self.nav_labels.append(title)
        content.append(title)
        item.set_child(content)
        item.add_css_class("nav-item")
        self.nav_buttons[name] = item
        self.nav.append(item)
        item.connect("toggled", lambda b: self.open_page(name) if b.get_active() else None)

    def open_page(self, name):
        if self.emergency:
            return
        if not self.nav_buttons[name].get_active():
            self.nav_buttons[name].set_active(True)
            return
        if self.current_page == "links" and name != "links":
            self.links.close()
        self.ensure_page(name)
        self.current_page = name
        self.stack.set_visible_child_name(name)
        if name == "tasks":
            self.render(reveal=True)
        elif name == "history":
            self.history_page.show()
        elif name == "overview":
            self.overview.show()
        elif name == "devices":
            self.devices.show()
        elif name == "management":
            self.management.show()
        elif name == "record":
            self.record.refresh()
        elif name == "dashboard":
            self.dashboard.refresh()
        elif name == "links":
            self.links.reload()
        if hasattr(self, "controls"):
            self.controls.update()

    def focus_search(self):
        self.open_page("tasks")
        self.search.grab_focus()

    def shortcuts(self):
        callbacks = {
            "<Control>f": self.focus_search,
            "<Control>1": lambda: self.open_page("overview"),
            "<Control>2": lambda: self.open_page("tasks"),
            "<Control>3": lambda: self.open_page("history"),
            "<Control>4": lambda: self.open_page("devices"),
            "<Control>5": lambda: self.open_page("management"),
            "<Control>6": lambda: self.open_page("record"),
            "<Control>7": lambda: self.open_page("dashboard"),
            "<Control>8": lambda: self.open_page("links"),
            "<Control>i": self.inspect_selected,
            "<Control>l": lambda: self.hold_sort.set_active(not self.hold_sort.get_active()),
            "<Control>p": lambda: self.freeze.set_active(not self.freeze.get_active()),
            "<Control>k": lambda: self.toggle_lock(None),
            "<Control>d": lambda: self.toggle_pin(None),
            "F5": lambda: self.refresh(None),
            "<Control>e": lambda: self.controls.request("terminate"),
            "<Control>q": self.quit_completely,
        }
        for i, (key, callback) in enumerate(callbacks.items()):
            name = f"shortcut{i}"
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda a, p, cb=callback: cb())
            self.window.add_action(action)
            self.set_accels_for_action("win." + name, [key])

    def begin_transfer(self):
        from threading import Thread

        from memory_session import MemorySession, SessionError

        if self.transferring:
            return
        self.transferring = True
        self.window.set_sensitive(False)
        self.status.set_text("正在切换到后台…")

        def prepare():
            try:
                fd = state.seal()
            except (ValueError, TypeError, OverflowError, OSError, SessionError, MemoryError):
                fd = None
            GLib.idle_add(self.transfer_ready, fd)

        try:
            state = MemorySession(self.timeline, self.table.pins, self.probe.mode if self.probe else "off")
            Thread(target=prepare, name="sky-background", daemon=True).start()
        except (RuntimeError, OSError, SessionError, MemoryError):
            self.transfer_ready(None)

    def transfer_ready(self, fd):
        self.transferring = False
        if self.window and self.keep and fd is not None:
            self.transfer = fd
            self.quit_completely()
        else:
            if fd is not None:
                os.close(fd)
            if self.window:
                self.window.set_sensitive(True)
                self.open_page("record")
                detail = "实时记录仍在继续。" if self.samples_current() else "已保留历史，请按 F5 重试采样。"
                self.record.background.status.set_text("未切换到后台。" + detail)
        return GLib.SOURCE_REMOVE

    def quit_completely(self):
        if self.keep:
            self.record.background.stop()
        if self.window:
            self.window.close()

    def on_close(self, *args):
        if not self.emergency:
            self.record.drain()
        if self.writes.defer_close():
            return True
        if self.keep and (self.timeline.points or (self.feed and self.feed.child.poll() is None)):
            self.begin_transfer()
            return True
        if not self.emergency:
            for name in ("links", "management", "record", "dashboard"):
                if panel := vars(self).get(name):
                    panel.close()
        self.controls.close()
        for opened in (self.inspector, self.owners, self.report_window):
            if opened:
                opened.window.close()
        if self.probe:
            self.probe.close()
            self.probe = None
        if self.notice_source:
            GLib.source_remove(self.notice_source)
            self.notice_source = None
        if self.watch_source:
            GLib.source_remove(self.watch_source)
            self.watch_source = None
        if self.feed:
            self.feed.close()
            self.feed = None
        if self.timeline:
            self.timeline.clear()
        self.window = None
        return False

    def notice(self, text):
        self.message.set_text(text)
        self.message.set_visible(True)
        if self.notice_source:
            GLib.source_remove(self.notice_source)
        self.notice_source = GLib.timeout_add_seconds(6, self.clear_notice)

    def clear_notice(self):
        self.message.set_visible(False)
        self.notice_source = None
        return GLib.SOURCE_REMOVE

    def samples_current(self):
        return (self.feed is not None and not self.stream_error and not self.restarting
                and self.last_sample is not None and self.feed.child.poll() is None
                and fresh(self.last_sample, self.timeline.expected_ms if self.timeline else 1000))

    def watch_feed(self):
        if self.feed and not self.stream_error and not self.transferring:
            if self.last_sample is None:
                if not fresh(self.feed.started_ms, 2000):
                    self.error("等待首次采样超时")
            elif not self.samples_current():
                self.error("采样已过期")
        return GLib.SOURCE_CONTINUE

    def error(self, text):
        self.abandon_first_search()
        self.stream_error = f"{text} · 读数已过期，按 F5 重试"
        self.status.set_text(self.stream_error)
        self.status.add_css_class("warning")
        self.empty.set_text(text)
        self.controls.close()
        self.selection_controls()
        if self.current_page == "links":
            self.links.sampled()
        elif self.current_page == "history":
            self.history_page.refresh_presence()
        if self.timeline is not None:
            self.overview.invalidate()
            self.timeline.next_gap = "采样中断，重新建立基线"
            self.record.background.sampling.invalidate()
            self.record.refresh()
            if "dashboard" in vars(self):
                self.dashboard.refresh(force=True)

    def reopen_feed(self, reaped=True):
        self.restarting = False
        if not self.window:
            return GLib.SOURCE_REMOVE
        if not reaped:
            self.error("仍在等待原采集器退出")
            return GLib.SOURCE_REMOVE
        self.feed = None
        self.last_sample = None
        self.table.request_step(restarting=True)
        try:
            self.start_feed(retry=True)
            self.stream_error = None
            self.status.set_text("正在重新读取数据…")
        except (OSError, RuntimeError, MemoryError):
            self.error("无法重新启动采集器，请检查可用资源和安装")
        return GLib.SOURCE_REMOVE

    def receive(self, frame):
        if self.transferring:
            return
        if "error" in frame:
            self.error(frame["error"])
            return
        if not fresh(frame["elapsed_ms"], self.timeline.expected_ms if self.timeline else 1000):
            self.error("收到过期采样")
            return
        recovering = self.stream_error is not None or self.last_sample is None
        self.stream_error = None
        self.last_sample = frame["elapsed_ms"]
        if self.probe:
            frame["hardware"] = self.probe.snapshot()
        if self.timeline is not None:
            point = self.timeline.append(frame, self.table.pins)
            frame["gap"] = point.gap
            self.record.background.progress()
            self.record.background.sampling.update(frame, self.timeline, self.feed, self.record.recorder)
            self.record.receive(point)
            if "dashboard" in vars(self):
                self.dashboard.refresh(force=recovering)
        pending, self.first_search = self.first_search, None
        painted = self.table.accept(frame)
        if self.current_page == "links":
            self.links.sampled()
        if self.current_page == "tasks":
            if (pending and painted and not self.table.frozen and pending[0] == self.search.get_text()
                    and self.search_focused() and fresh(pending[1], 1000)):
                self.pick_first()
                if self.table.selected is not None:
                    return
            if painted or recovering:
                self.render()
        else:
            if self.current_page == "history" and self.history_page.archive is not None:
                self.status.set_text("长期记录    ·    只读")
            else:
                self.status.set_text(f"●  实时监控    {stamp(frame['wall_ms'])}")
            self.status.remove_css_class("warning")
            self.resize_navigation()
            if self.current_page == "overview":
                self.overview.show()
            elif self.current_page == "history":
                if self.history_page.archive is None:
                    self.history_page.show()
                else:
                    self.history_page.refresh_presence()
            elif self.current_page == "devices":
                self.devices.show()

    def render(self, reveal=False):
        if self.current_page != "tasks":
            if self.current_page == "overview":
                self.overview.show()
            elif self.current_page == "devices":
                self.devices.show()
            return
        table, frame = self.table, self.table.frame
        if not frame:
            return
        self.grid.render(table, reveal)
        self.empty.set_visible(not table.rows)
        self.empty.set_text("没有匹配的进程")
        self.selection_controls()
        status = "显示已暂停" if table.frozen else "实时监控"
        if self.last_sample is None:
            status = "等待采样，显示上次读数"
        self.status.set_text(self.stream_error or f"●  {status}    {stamp(frame['wall_ms'])}")
        if table.frozen or self.stream_error:
            self.status.add_css_class("warning")
        else:
            self.status.remove_css_class("warning")
        if not self.emergency:
            cpu, mem = frame["cpu"], frame["memory"]
            self.cpu.update(percent(cpu and cpu["busy"]),
                            cpu_caption(frame),
                            [p[0] for p in table.trace])
            self.memory.update(size(mem and mem["used"], table.binary),
                               f"共 {size(mem and mem['total'], table.binary)}    可用 {size(mem and mem['available'], table.binary)}",
                               [p[1] for p in table.trace])
        scale = "整机 100%" if table.normalized else "单核 100%"
        window = f"{frame['window_ms'] / 1000:.2f} 秒" if frame["window_ms"] else "建立基线"
        pruned = f"已移除 {table.retired_pruned} 个旧退出行  ·  " if table.retired_pruned else ""
        self.footer.set_text(f"{pruned}显示 {len(table.rows)} 项  ·  当前 {len(table.live)} 个进程  ·  CPU {scale}  ·  采样间隔 {window}  ·  未读 {frame['unreadable']}  ·  跳帧 {frame['dropped'] + (self.feed.dropped if self.feed else 0)}")

    def search_changed(self, entry):
        self.table.query = entry.get_text()
        self.table.rebuild()
        self.render()

    def abandon_first_search(self, *_):
        self.first_search = None

    def search_focused(self):
        focused = self.window.get_focus()
        return focused is self.search or (focused is not None and focused.is_ancestor(self.search))

    def pick_first(self, *_):
        self.table.query = self.search.get_text()
        # Keep only an explicit Enter pressed while the first snapshot is pending.
        # An edit, focus change, error or first non-match consumes the request.
        self.first_search = None
        if self.table.frame is None:
            if (self.table.query.strip() and not self.stream_error and self.search_focused()
                    and not self.table.frozen and self.current_page == "tasks"):
                self.first_search = (self.table.query, boot_ms())
            return
        self.table.rebuild()
        if self.table.rows:
            index = next((i for i, p in enumerate(self.table.rows) if not p.get("group")), 0)
            self.table.select(index)
            self.render(reveal=True)
            self.grid.view.grab_focus()

    def change_process_view(self, dropdown, _):
        self.table.set_view(("tasks", "apps", "tree")[dropdown.get_selected()])
        self.render(reveal=True)

    def activate_row(self, _, index):
        if self.table.expand_or_collapse(index):
            self.render(reveal=True)
        elif index < len(self.table.order) and self.table.order[index] == self.table.selected:
            self.inspect_selected()

    def inspect_selected(self, *_):
        if self.emergency or self.current_page != "tasks" or not self.inspect.get_sensitive():
            return
        self.inspect_instance(self.table.selected)

    def inspect_instance(self, key):
        if not self.window or self.emergency or self.transferring or not self.samples_current():
            return
        from inspection import Inspector
        if self.inspector:
            self.inspector.window.close()
        self.inspector = Inspector(self, key)

    def find_owners(self, *_):
        dialog = Gtk.FileDialog(title="选择要查找占用者的本地文件")
        dialog.open(self.window, None, self.file_chosen)

    def file_chosen(self, dialog, result):
        try:
            path = dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        if not path:
            self.notice("仅支持本地文件")
            return
        self.inspect_file(path)

    def inspect_file(self, path):
        if not self.window or self.emergency:
            return
        from inspection import Owners
        if self.owners:
            self.owners.window.close()
        self.owners = Owners(self, path)

    def sort_changed(self, dropdown, _):
        self.table.sort = SORTS[dropdown.get_selected()]
        self.table.descending = self.table.sort not in ("name", "pid")
        self.table.rebuild()
        self.render(reveal=True)

    def hold_changed(self, widget):
        self.table.hold_order = widget.get_active()
        widget.set_label("恢复排序" if self.table.hold_order else "暂停排序")
        self.sort.set_sensitive(not self.table.hold_order)
        if not self.emergency:
            self.process_view.set_sensitive(not self.table.hold_order)
        self.table.rebuild()
        self.render(reveal=True)

    def freeze_changed(self, widget):
        self.table.freeze(widget.get_active())
        widget.set_label("恢复刷新" if self.table.frozen else "暂停刷新")
        self.render(reveal=True)

    def refresh(self, *_):
        if self.restarting or self.transferring:
            return
        if self.stream_error:
            self.restarting = True
            if self.feed and not self.feed.closed:
                self.feed.close(then=self.reopen_feed)
            else:
                self.reopen_feed(not self.feed or self.feed.child.poll() is not None)
            return
        if self.probe:
            self.probe.retry()
        if self.current_page == "links":
            self.links.reload()
            return
        if self.feed:
            self.table.request_step()
            self.feed.send("sample")

    def selected(self, index):
        self.table.select(index)
        self.selection_controls()

    def selection_controls(self):
        p = self.table.selection()
        visible = p is not None and self.table.selected in self.table.order
        active = visible and not p.get("exited")
        self.lock.set_sensitive(active or (visible and self.table.locked == self.table.selected))
        self.pin.set_sensitive(active or (visible and self.table.selected in self.table.pins))
        if not self.emergency:
            self.inspect.set_sensitive(active and not self.table.frozen and self.samples_current())
        self.controls.update()
        self.lock.set_label("解除锁定" if self.table.locked else "锁定位置")
        self.pin.set_label("取消关注" if self.table.selected in self.table.pins else "固定关注")
        if visible:
            state = f"{p['threads']} 个线程" if active else "已退出"
            self.info.set_text(f"{p['name']}    PID {p['pid']}    ·    {state}")
        elif self.table.selected in self.table.order and self.table.selected[1] == "app":
            group = self.table.rows[self.table.order.index(self.table.selected)]
            self.info.set_text(f"可见 {group['members']} 个成员  ·  双击展开或折叠  ·  共享内存不直接求和")
        else:
            self.info.set_text("选择一行可锁定位置或固定关注")

    def toggle_pin(self, *_):
        if self.pin.get_sensitive():
            self.table.toggle_pin()
            self.render(reveal=True)

    def toggle_lock(self, *_):
        if self.lock.get_sensitive():
            self.table.toggle_lock()
            self.table.rebuild()
            self.render(reveal=True)


def main():
    parser = argparse.ArgumentParser(description="天空洞察 · Sky Insight")
    parser.add_argument("--version", action="version", version=f"Sky Insight {VERSION}")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--emergency', action='store_true', help='独立启动应急进程表')
    modes.add_argument("--stop-background", action="store_true", help="停止本次后台记录")
    modes.add_argument("--background-status", action="store_true", help="查看当前后台状态")
    modes.add_argument("--sampling-status", action="store_true", help="读取运行中会话的采样延迟、队列和丢样计数")
    modes.add_argument("--login", action="store_true", help="仅在已允许登录记录时启动")
    args = parser.parse_args()
    if args.login or args.background_status or args.stop_background or args.sampling_status:
        parser.error("请仅指定一个完整的会话选项")
    GLib.set_application_name("天空洞察")
    if args.emergency:
        return Monitor(True).run([sys.argv[0]])
    from memory_session import SessionError, receive, switch
    try:
        app = Monitor(restored=receive())
        result = app.run([sys.argv[0]])
        if app.transfer is not None:
            switch(app.transfer, background=True)
        return result
    except (SessionError, OSError) as exc:
        print(f"前后台切换失败，{type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
