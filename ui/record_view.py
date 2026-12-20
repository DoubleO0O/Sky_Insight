"""The archive is opt-in and never opened while constructing the window."""

import sqlite3
from pathlib import Path
from threading import Thread

from archive import ArchiveError, Policy
from background import Background
from gi.repository import Gio, GLib, Gtk, Pango
from memory_session import INTERVALS
from model import size
from recording import Recorder, browse, clear, default_folder, explain
from widgets import box, button, label

PERIODS = (1, 2, 5, 10, 30, 60)
SPANS = (1800, 3600, 28800, 86400, 604800, 2592000)
LIMITS = (16, 64, 256, 1024, 4096)


def choice(parent, name, choices, index):
    group = box(True, 5)
    group.append(label(name, "muted"))
    picker = Gtk.DropDown.new_from_strings(choices)
    picker.set_selected(index)
    group.append(picker)
    parent.append(group)
    return picker


class RecordView:
    def __init__(self, app):
        self.app = app
        self.root = default_folder()
        self.recorder = None
        self.draining = None
        self.loading = False
        self.page = None
        self.read_info = None
        self.closed = False
        self.confirmation = None
        self.widget = box(True, 12, "content")
        title = box()
        title.append(label("采样与记录", "title", hexpand=True))
        title.append(button("查看实时历史", self.return_live))
        self.widget.append(title)
        self.body = box(True, 12)
        self.widget.append(
            Gtk.ScrolledWindow(child=self.body, vexpand=True, hexpand=True)
        )
        memory = self.section("内存历史")
        grid = box(spacing=18)
        self.interval = choice(
            grid, "采样周期", ["0.25 秒", "0.5 秒", "1 秒", "2 秒", "5 秒", "10 秒"], 2
        )
        self.interval.connect("notify::selected", self.frequency)
        self.retention = choice(grid, "保留时长", ["15 分钟", "30 分钟", "60 分钟"], 0)
        self.retention.connect("notify::selected", self.change_minutes)
        memory.append(grid)
        self.memory_usage = label("", "caption", wrap=True)
        memory.append(self.memory_usage)
        self.delay = label("等待首个采样点…", "caption", wrap=True)
        memory.append(self.delay)
        self.memory_section = memory
        self.background = Background(self)
        self.archive = self.section("长期本地记录")
        self.archive.append(
            label(
                "默认关闭。开启后保存系统指标、压力、主要进程的名称及实例信息。"
                "不保存命令行、文件列表、连接地址或窗口标题。仅当前用户可读。",
                wrap=True,
            )
        )
        self.options = box(True, 10)
        self.archive.append(self.options)
        policy = box(spacing=16)
        self.period = choice(policy, "写入周期", [f"{p} 秒" for p in PERIODS], 2)
        self.span = choice(
            policy,
            "保留时长",
            ["30 分钟", "1 小时", "8 小时", "1 天", "7 天", "30 天"],
            3,
        )
        self.limit = choice(policy, "文件上限", [f"{s} MiB" for s in LIMITS], 1)
        self.options.append(policy)
        self.circular = Gtk.CheckButton(label="达到时长或空间上限后循环覆盖最旧记录")
        self.options.append(self.circular)
        self.options.append(
            label(
                "默认达到任一上限即停止。写入不会快于实际采样，短于采样间隔的峰值可能漏记。"
                "空间上限指数据库文件，事务还需要临时空间。",
                "caption",
                wrap=True,
            )
        )
        path = box()
        self.destination = label("", ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True)
        path.append(self.destination)
        path.append(button("选择目录", self.choose))
        self.options.append(path)
        controls = box()
        self.start = button("开始记录", self.begin)
        self.start.add_css_class("suggested-action")
        self.pause = button("暂停写入", self.toggle_pause)
        self.stop = button("停止记录", self.end)
        for obj in (self.start, self.pause, self.stop):
            controls.append(obj)
        self.archive.append(controls)
        self.status = label("", "muted", wrap=True)
        self.archive.append(self.status)
        self.saved = self.section("读取与清除")
        buttons = box()
        self.open = button("打开长期记录", lambda _: self.read())
        self.delete = button("清除所选记录库", self.erase)
        buttons.append(self.open)
        buttons.append(self.delete)
        self.saved.append(buttons)
        self.result = label(
            "按页读取所选目录中的记录，打开后可在历史页回看或导出。",
            "caption",
            wrap=True,
        )
        self.saved.append(self.result)
        self.refresh()

    def section(self, title):
        panel = box(True, 10, "surface")
        panel.add_css_class("history-panel")
        panel.append(label(title, "section-title"))
        self.body.append(panel)
        return panel

    def change_minutes(self, picker, *_):
        self.app.history_page.minutes.set_selected(picker.get_selected())
        # A shorter window may have discarded samples, even with no live feed.
        self.update_memory_usage()

    def update_memory_usage(self):
        line = self.app.timeline
        amount = size(line.estimated_bytes, self.app.table.binary)
        self.memory_usage.set_text(
            f"已记录 {len(line.points)} 个采样点，内存估算 {amount}。"
            "包括保留的进程记录，不含界面和实时进程表。完全退出后清空，未记录的时段无法恢复。"
        )

    def frequency(self, picker, *_):
        ms = INTERVALS[picker.get_selected()]
        self.app.timeline.expected_ms = ms
        if self.app.feed:
            self.app.feed.send(f"interval {ms}")
        self.refresh()

    def refresh(self):
        line = self.app.timeline
        data = self.background.sampling.counters.data
        if self.app.stream_error:
            self.delay.set_text(self.app.stream_error)
        elif data:
            self.delay.set_text(
                f"扫描 {data['scan_us'] / 1000:.1f} ms    ·    采样到接收 {data['latency_ms']} ms    ·    "
                f"采集器丢样 {data['engine_dropped']}    ·    界面跳帧 {data['view_dropped']}"
            )
        self.retention.set_selected((15, 30, 60).index(line.minutes))
        binary = self.app.table.binary
        if self.read_info:
            count, total = self.read_info
            self.result.set_text(f"共 {count} 点    ·    文件 {size(total, binary)}")
        self.update_memory_usage()
        self.destination.set_text(str(self.root / "sky-insight-history"))
        self.destination.set_tooltip_text(self.destination.get_text())
        rec = self.recorder
        busy = bool(rec and rec.thread.is_alive())
        active = bool(rec and rec.active)
        if rec:
            self.status.set_text(
                f"{rec.status()}    ·    本次写入 {rec.written} 点    ·    "
                f"文件 {size(rec.used, binary)}    ·    丢样 {rec.dropped}"
            )
        else:
            self.status.set_text("尚未开启长期记录")
        self.options.set_sensitive(not busy and not self.loading)
        self.start.set_sensitive(not busy and not self.loading)
        self.pause.set_sensitive(active)
        self.pause.set_label("继续写入" if rec and rec.paused else "暂停写入")
        self.stop.set_sensitive(active)
        self.open.set_sensitive(not self.loading)
        self.delete.set_sensitive(
            not busy and not self.loading and bool(self.page and self.page.points)
        )

    def choose(self, *_):
        dialog = Gtk.FileDialog(title="选择能保证个人文件权限的本地目录")
        dialog.select_folder(self.app.window, None, self.folder)

    def folder(self, chooser, reply):
        try:
            path = chooser.select_folder_finish(reply).get_path()
        except GLib.Error:
            return
        if (
            not path
            or self.closed
            or self.loading
            or self.confirmation
            or (self.recorder and self.recorder.thread.is_alive())
        ):
            return
        if Path(path) == self.root:
            return
        self.root = Path(path)
        # A stopped writer and its error belong to the previous directory.
        self.recorder = None
        self.app.nav_time.set_text("本地采样")
        self.app.nav_time.set_tooltip_text(None)
        self.app.record_indicator.set_visible(False)
        self.app.record_indicator.set_tooltip_text(None)
        self.page = None
        self.read_info = None
        self.app.history_page.use_archive(None)
        self.result.set_text("目录已更改，请重新打开该位置的记录。")
        self.refresh()

    def ask(self, title, detail, verb, callback):
        if self.confirmation:
            return
        dialog = Gtk.AlertDialog(message=title, detail=detail)
        dialog.set_buttons(["取消", verb])
        dialog.set_cancel_button(0)
        dialog.set_default_button(0)
        self.confirmation = Gio.Cancellable()

        def decided(dialog, result):
            self.confirmation = None
            try:
                if dialog.choose_finish(result) == 1 and not self.closed:
                    callback()
            except GLib.Error:
                return

        dialog.choose(self.app.window, self.confirmation, decided)

    def begin(self, *_):
        policy = Policy(
            PERIODS[self.period.get_selected()],
            SPANS[self.span.get_selected()],
            LIMITS[self.limit.get_selected()] * 1024**2,
            self.circular.get_active(),
        )
        behaviour = (
            "到限后不可撤销地替换最旧记录。"
            if policy.circular
            else "达到时长或空间上限后停止，不覆盖旧记录。"
        )
        text = (
            f"{self.destination.get_text()}\n每 {policy.period} 秒写入一次，"
            f"保留 {self.span.get_selected_item().get_string()}，上限 {size(policy.limit)}。\n"
            + behaviour
            + "\n记录中包含进程名称和实例标识。停止后文件仍保留，直到手动清除。"
        )
        root = self.root
        self.ask(
            "开始长期本地记录？", text, "确认开始", lambda: self.record(policy, root)
        )

    def record(self, policy, root=None):
        if (
            self.loading
            or (root is not None and root != self.root)
            or (self.recorder and self.recorder.thread.is_alive())
        ):
            return
        self.recorder = Recorder(self.root, policy)
        self.recorder.start()
        self.refresh()

    def toggle_pause(self, *_):
        if self.recorder:
            self.recorder.pause(not self.recorder.paused)
            self.refresh()

    def end(self, *_):
        if self.recorder:
            self.recorder.stop()
            self.refresh()

    def receive(self, point):
        if self.recorder:
            self.recorder.offer(point)
            text = "长期记录" if self.recorder.active else "本地采样"
            if self.recorder.active and self.recorder.paused:
                text = "写入已暂停"
            if self.recorder.failure:
                text = "记录已停止"
            self.app.nav_time.set_text(text)
            self.app.nav_time.set_tooltip_text(self.recorder.status())
            self.app.record_indicator.set_label(text)
            self.app.record_indicator.set_tooltip_text(self.recorder.status())
            self.app.record_indicator.set_visible(
                self.recorder.active or self.recorder.failure
            )
        if self.app.current_page == "record":
            self.refresh()

    def read(self, *, before=None, after=None):
        if self.loading:
            return
        root = self.root
        view = self.app.history_page
        previous = view.archive
        paging = before is not None or after is not None
        if paging and previous is None:
            return
        if previous:
            view.archive_status("正在读取长期记录，当前页仍可查看。", loading=True)
        self.run(
            lambda: browse(root, before=before, after=after),
            request=(self.app.current_page, previous, paging),
        )

    def erase(self, *_):
        if self.page and self.page.points and self.delete.get_sensitive():
            page, root = self.page, self.root

            def confirmed():
                if (
                    self.page is not page
                    or self.root != root
                    or not self.delete.get_sensitive()
                ):
                    self.read_info = None
                    self.result.set_text("记录选择已改变，请重新打开并确认清除")
                    return
                self.run(lambda: clear(root, page.proof), clearing=True)

            self.ask(
                "清除整个记录库？",
                self.destination.get_text()
                + "\n清除该位置的全部长期记录，不只清除当前页。此操作不可撤销。"
                "内存中的实时采样不受影响。",
                "全部清除",
                confirmed,
            )

    def run(self, operation, *, clearing=False, request=None):
        if self.loading:
            return
        self.loading = True
        self.read_info = None
        self.refresh()
        self.result.set_text("正在核对记录…")
        finish = self.app.writes.begin("记录库变更") if clearing else None

        def work():
            try:
                value = operation()
            except (OSError, ValueError, MemoryError, sqlite3.Error, ArchiveError) as error:
                value = explain(error)
            GLib.idle_add(self.complete, value, finish, request)

        try:
            Thread(target=work, name="sky-archive-read", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            self.complete("无法启动记录任务，请稍后再试。", finish, request)

    def complete(self, value, finish, request=None):
        self.loading = False
        if finish:
            finish(value if isinstance(value, str) else None)
        if self.closed:
            return GLib.SOURCE_REMOVE
        view = self.app.history_page
        self.read_info = None
        if request:
            origin, previous, paging = request
            if self.app.current_page != origin or view.archive is not previous:
                # Navigation, especially an explicit return to live, wins over
                # a slow read. Never change the export source on a late reply.
                if previous is not None and view.archive is previous:
                    view.archive_status()
                self.page = None
                self.result.set_text("页面已切换，未载入此次读取的记录。")
                self.refresh()
                return GLib.SOURCE_REMOVE
            if paging and isinstance(value, tuple) and value[0].source != previous.source:
                value = "记录库已清除或更换，请重新打开。"
        if isinstance(value, tuple) and not value[0].points:
            value = (
                "此页已不可用，记录库中仍有采样。"
                if value[1]["count"] else "此记录库尚无采样。"
            )
        if isinstance(value, str):
            self.page = None
            self.result.set_text(value)
            if view.archive:
                view.archive_status(value + " 仍显示原页，导出范围不变。可点“最新页”重新读取。")
            if self.app.current_page != "history" or not view.archive:
                self.app.open_page("record")
        elif value is None:
            self.page = None
            view.use_archive(None)
            self.result.set_text(
                "当前记录库已清除。数据库可复用空闲页，文件大小可能不变。"
            )
        else:
            self.page, info = value
            self.read_info = info["count"], info["bytes"]
            view.use_archive(self.page)
            self.app.open_page("history")
        self.refresh()
        return GLib.SOURCE_REMOVE

    def return_live(self, *_):
        self.app.history_page.use_archive(None)
        self.app.open_page("history")

    def drain(self):
        """Stop accepting samples, then wait asynchronously for this writer only."""
        recorder = self.recorder
        if not recorder or recorder is self.draining or not recorder.thread.is_alive():
            return
        recorder.stop()
        self.draining = recorder
        finish = self.app.writes.begin("长期记录")

        def flushed():
            if recorder.thread.is_alive():
                return GLib.SOURCE_CONTINUE
            if self.draining is recorder:
                self.draining = None
            finish(recorder.status() if recorder.failure else None)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(50, flushed)

    def close(self):
        self.closed = True
        if self.confirmation:
            self.confirmation.cancel()
        if self.recorder:
            self.recorder.stop()
