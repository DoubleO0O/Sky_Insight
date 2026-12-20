"""Preview a frozen selection and publish exactly the approved report."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gi.repository import Gdk, GLib, Gtk, Pango
from history import METRICS
from inspection import sheet
from model import sample_time, size
from report import FORMATS, Report, preview, write_new
from widgets import box, button, label


def sources(points):
    groups = {}
    individuals = {}
    for point in reversed(points):
        for task in point.tasks:
            if task.application:
                groups.setdefault(task.application, task.app_name)
            individuals.setdefault(task.key(point.boot), task.name)
    labels = ["仅系统指标"]
    keys = [{}]
    for i, (group, name) in enumerate(groups.items(), 1):
        labels.append(f"应用 {i}  ·  {name}")
        keys.append({"application": group})
    for i, (key, name) in enumerate(individuals.items(), 1):
        labels.append(f"{name}   ·   PID {key[1]}   ·   实例 {i}")
        keys.append({"task": key})
    return labels, keys


class ReportWindow:
    def __init__(self, app, points, *, archived=False):
        self.app = app
        self.points = tuple(points)
        self.archived = archived
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sky-export")
        self.pending = None
        self.rendered = None
        self.closed = False
        self.saving = False
        self.choosing = False
        self.window, content = sheet(app, "导出报告 · Sky Insight", 980, 665)
        self.window.connect("close-request", self.close)
        title = box()
        title.append(label("导出报告", "title", hexpand=True))
        self.format = Gtk.DropDown.new_from_strings(list(FORMATS.values()))
        title.append(self.format)
        content.append(title)
        content.append(
            label(
                "预览只含选中的数值和时间。进程使用本次报告的编号，不包含用户名、原始名称、路径、参数或网络地址。",
                "caption",
                wrap=True,
            )
        )
        self.area = box(spacing=14, vexpand=True)
        content.append(self.area)
        filters = box(True, 9, "surface")
        filters.add_css_class("history-panel")
        options = Gtk.ScrolledWindow(child=filters, min_content_width=246)
        options.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.area.append(options)
        filters.append(label("时段", "section-title"))
        self.duration = Gtk.DropDown.new_from_strings(
            ["历史页所选范围", "其中最后 1 分钟", "其中最后 5 分钟", "其中最后 15 分钟"]
        )
        filters.append(self.duration)
        self.range = label("", "caption", wrap=True)
        filters.append(self.range)
        filters.append(label("对象", "section-title"))
        titles, self.keys = sources(self.points)
        self.subject = Gtk.DropDown.new_from_strings(titles)
        self.subject.set_enable_search(True)
        self.subject.set_tooltip_text("仅显示历史中保留过的应用和进程。不同启动实例分别列出。")
        filters.append(self.subject)
        filters.append(label("指标", "section-title"))
        self.fields = {}
        for name, (title, unit) in METRICS.items():
            tick = Gtk.CheckButton(
                label=f"{title}  ·  {unit}", active=name in ("cpu", "memory", "disk_write", "net_down")
            )
            filters.append(tick)
            self.fields[name] = tick
            tick.connect("toggled", self.invalidate)
        body = box(True, 9, "surface", hexpand=True)
        body.add_css_class("history-panel")
        body.append(label("脱敏预览", "section-title"))
        self.area.append(body)
        self.preview = Gtk.TextView(
            editable=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            cursor_visible=False,
            top_margin=12,
            bottom_margin=12,
            left_margin=12,
            right_margin=12,
        )
        self.picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True, child=self.preview)
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        body.append(self.scroll)
        self.note = label("", "caption", wrap=True)
        body.append(self.note)
        footer = box()
        self.status = label("", "muted", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        footer.append(self.status)
        footer.append(button("关闭", lambda _: self.window.close()))
        self.create = button("生成预览", self.prepare)
        footer.append(self.create)
        self.save = button("另存为…", self.choose)
        self.save.add_css_class("suggested-action")
        footer.append(self.save)
        content.append(footer)
        for selector in (self.subject, self.format, self.duration):
            selector.connect("notify::selected", self.invalidate)
        self.window.present()
        self.invalidate()
        self.prepare()

    def present_for(self, points, *, archived):
        if self.saving or self.choosing:
            self.app.notice("上一份报告正在保存或选择文件，请完成后再导出当前时段。")
            return
        points = tuple(points)
        # Equal timestamps need not have the same readings or retained tasks.
        # Only another explicit export replaces the snapshot, never a live tick.
        if self.archived != archived or self.points != points:
            titles, keys = sources(points)
            self.points, self.archived, self.keys = points, archived, keys
            self.subject.set_model(Gtk.StringList.new(titles))
            self.subject.set_selected(0)
            self.duration.set_selected(0)
            self.prepare()
        self.window.present()

    def subset(self):
        seconds = (0, 60, 300, 900)[self.duration.get_selected()]
        if not seconds:
            return self.points
        end = self.points[-1]
        begin = len(self.points) - 1
        while begin > 0:
            prev = self.points[begin - 1]
            if prev.boot != end.boot or not 0 <= end.elapsed_ms - prev.elapsed_ms <= seconds * 1000:
                break
            begin -= 1
        return self.points[begin:]

    def invalidate(self, *_):
        if self.pending:
            self.pending.cancel()
            self.pending = None
        self.rendered = None
        points = self.subset()
        source = "长期记录" if self.archived else "内存记录"
        self.range.set_text(
            f"{source}  ·  {len(points)} 点\n"
            f"从 {sample_time(points[0].wall_ms)}\n至 {sample_time(points[-1].wall_ms)}"
        )
        self.save.set_sensitive(False)
        self.create.set_sensitive(True)
        self.preview.get_buffer().set_text("")
        self.picture.set_paintable(None)
        self.status.set_text("选择条件后生成预览")
        self.note.set_text("预览使用最近一次点击“导出报告”时选定的记录。")

    def prepare(self, *_):
        self.invalidate()
        self.status.set_text("正在生成…")
        self.create.set_sensitive(False)
        kind = tuple(FORMATS)[self.format.get_selected()]
        key = self.keys[self.subject.get_selected()]
        metrics = tuple(name for name, tick in self.fields.items() if tick.get_active())
        points = self.subset()

        def run():
            doc = Report(points, metrics, **key)
            return doc, kind, preview(doc, kind)

        try:
            self.pending = self.pool.submit(run)
        except (RuntimeError, OSError, MemoryError):
            self.create.set_sensitive(True)
            self.status.set_text("无法启动预览，请稍后重试")
            return
        self.pending.add_done_callback(lambda f: GLib.idle_add(self.prepared, f))

    def prepared(self, job):
        if self.closed or self.pending is not job:
            return GLib.SOURCE_REMOVE
        self.create.set_sensitive(True)
        self.pending = None
        try:
            doc, kind, result = job.result()
            if kind == "png":
                image = Gdk.Texture.new_from_bytes(GLib.Bytes.new(result["preview"]))
                self.picture.set_paintable(image)
                self.scroll.set_child(self.picture)
            else:
                self.preview.get_buffer().set_text(result["preview"].decode("utf-8-sig", errors="ignore"))
                self.scroll.set_child(self.preview)
        except ValueError as exc:
            self.status.set_text(str(exc))
            return GLib.SOURCE_REMOVE
        except (OSError, RuntimeError, ImportError, GLib.Error, TypeError, MemoryError, OverflowError):
            self.status.set_text("预览生成失败，请检查图片组件或改用文字格式")
            return GLib.SOURCE_REMOVE
        self.rendered = (doc, kind, result)
        self.save.set_sensitive(True)
        self.status.set_text(
            f"已预览   ·   {size(result['length'])}   ·   SHA-256  {result['sha256'][:12]}…"
        )
        self.note.set_text(
            "预览显示前 16,000 字节，保存将包含完整所选数据。"
            if result["limited"]
            else "将保存上方全部内容。已有文件不会被覆盖。"
        )
        return GLib.SOURCE_REMOVE

    def choose(self, *_):
        if self.closed or not self.rendered or self.saving or self.choosing:
            return
        dialog = Gtk.FileDialog(title="将报告保存为新文件")
        dialog.set_initial_name("sky-insight-" + str(self.points[-1].wall_ms) + "." + self.rendered[1])
        self.choosing = True
        try:
            dialog.save(self.window, None, self.destination, self.rendered)
        except GLib.Error:
            self.choosing = False
            self.status.set_text("无法打开文件选择窗口，请重试")

    def destination(self, dialog, reply, approved):
        self.choosing = False
        try:
            path = dialog.save_finish(reply).get_path()
        except GLib.Error:
            return
        if self.closed or approved is not self.rendered:
            return
        if not path or not Path(path).is_absolute():
            self.status.set_text("请选择一个新的本地文件")
            return
        self.publish(path)

    def publish(self, path):
        if self.closed or self.saving or not self.rendered:
            return
        finish = self.app.writes.begin("报告")
        self.saving = True
        doc, kind, proof = self.rendered
        self.window.set_sensitive(False)
        self.status.set_text("正在保存…")
        try:
            future = self.pool.submit(
                write_new, path, doc, kind, proof["sha256"], image=proof["preview"] if kind == "png" else None
            )
        except (RuntimeError, OSError, MemoryError):
            self.complete(finish, "无法启动保存，请稍后重试")
            return
        future.add_done_callback(lambda f: GLib.idle_add(self.saved, f, finish))

    def saved(self, future, finish):
        error = None
        try:
            future.result()
        except FileExistsError:
            error = "文件已存在，请选择新名称"
        except PermissionError:
            error = "请在支持私有文件权限的个人目录中保存，并检查写入权限"
        except Exception:  # noqa: BLE001 - never expose a private path or strand the close request.
            error = "无法保存，请检查磁盘空间、目录权限与文件系统支持"
        self.complete(finish, error)
        return GLib.SOURCE_REMOVE

    def complete(self, finish, error):
        self.saving = False
        try:
            if not self.closed:
                self.window.set_sensitive(True)
                self.status.set_text(error or "报告已保存，与预览校验值一致")
            elif error and self.app.window:
                self.app.notice("报告未保存。" + error)
        finally:
            # This may close the window or replace this process with the recorder.
            finish(error)

    def close(self, *_):
        self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=not self.saving)
        if self.app.report_window is self:
            self.app.report_window = None
        return False
