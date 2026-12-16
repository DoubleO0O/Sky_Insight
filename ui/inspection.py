"""Read-only process inspection and explicit local file navigation."""

from datetime import datetime

from details import display
from device_view import Sections
from devices import speed
from gi.repository import Gdk, Gio, GLib, Gtk, Pango
from groups import task_name
from jobs import Reader
from model import STATES, percent, size, stamp
from widgets import box, button, label

TABS = ("basic", "memory", "files", "connections")
NOTES = {
    "basic": "CPU 按单核 100% 计，常驻内存是包含共享页的快速估算。读写量为内核记账值，可能受缓存影响。",
    "memory": "按需读取 smaps_rollup。PSS 按共享者分摊。USS 估计为 Private_Clean + Private_Dirty。单列 hugetlb，不计入 USS 或 PSS。",
    "files": "只列有权访问的普通文件和目录。定位前会核对路径、设备和 inode。仅传递所选文件给本地 Sky Harbor。",
    "connections": "仅列本进程持有描述符的 TCP、UDP 连接。本机地址在左，对端在右。可能与其他进程共享，进程流量归属未知。未读取通信内容。",
}


def started_at(frame, task):
    uptime = (frame.get("system") or {}).get("uptime")
    hz = frame.get("ticks_per_second")
    if uptime is None or not hz:
        return "—"
    return datetime.fromtimestamp(frame["wall_ms"] / 1000 - uptime + task["start"] / hz).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


class PickList:
    def __init__(self):
        self.model = Gtk.StringList.new([])
        self.selection = Gtk.SingleSelection.new(self.model)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup)
        factory.connect("bind", self.bind)
        self.view = Gtk.ListView(model=self.selection, factory=factory)
        self.widget = Gtk.ScrolledWindow(child=self.view, vexpand=True, hexpand=True)
        self.widget.add_css_class("surface")
        self.widget.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.items = []

    @staticmethod
    def setup(_, item):
        item.set_child(
            label(
                "",
                "cell",
                ellipsize=Pango.EllipsizeMode.MIDDLE,
                margin_start=12,
                margin_end=12,
                margin_top=10,
                margin_bottom=10,
            )
        )

    @staticmethod
    def bind(_, item):
        text = item.get_item().get_string()
        item.get_child().set_text(text)
        item.get_child().set_tooltip_text(text)

    def update(self, items, describe):
        self.items = items
        self.selection.set_selected(Gtk.INVALID_LIST_POSITION)
        self.model.splice(0, self.model.get_n_items(), [describe(item) for item in items])

    def selected(self):
        index = self.selection.get_selected()
        if index < len(self.items):
            return self.items[index]
        return None


def sheet(app, title, width=800, height=590):
    window = Gtk.Window(
        title=title,
        transient_for=app.window,
        destroy_with_parent=True,
        modal=False,
        default_width=width,
        default_height=height,
    )
    window.add_css_class("insight")
    content = box(True, 12, "content")
    window.set_child(content)
    keys = Gtk.EventControllerKey()

    def close(_, keyval, keycode, state):
        if keyval == Gdk.KEY_Escape:
            window.close()
            return True
        return False

    keys.connect("key-pressed", close)
    window.add_controller(keys)
    return window, content


class Inspector:
    def __init__(self, app, key):
        self.app, self.key = app, key
        self.reader = Reader("details.py")
        self.location = None
        self.data = {}
        self.tab = "basic"
        self.window, self.content = sheet(app, "进程详情 · Sky Insight")
        self.window.connect("close-request", self.close)
        head = box()
        self.title = label("", "title", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        head.append(self.title)
        self.tab_picker = Gtk.DropDown.new_from_strings(["概况与 I/O", "精细内存", "打开文件", "网络连接"])
        self.tab_picker.connect("notify::selected", self.select_tab)
        head.append(self.tab_picker)
        self.refresh = button("重新读取", self.reload, icon="view-refresh-symbolic")
        head.append(self.refresh)
        self.content.append(head)
        self.hint = label("", "caption", wrap=True)
        self.content.append(self.hint)
        self.groups = Sections()
        self.panel = Gtk.ScrolledWindow(child=self.groups.widget, vexpand=True)
        self.panel.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.content.append(self.panel)
        self.items = PickList()
        self.content.append(self.items.widget)
        self.items.selection.connect("notify::selected", self.choose_file)
        self.path = label("", "cell", selectable=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.content.append(self.path)
        foot = box()
        self.status = label("", "caption", hexpand=True, wrap=True)
        foot.append(self.status)
        self.reveal = button("在 Harbor 中定位", self.reveal_file)
        foot.append(self.reveal)
        foot.append(button("关闭", lambda _: self.window.close()))
        self.content.append(foot)
        self.window.present()
        self.reload()

    def close(self, *_):
        self.reader.stop()
        if self.app.inspector is self:
            self.app.inspector = None
        return False

    def select_tab(self, picker, _):
        self.tab = TABS[picker.get_selected()]
        self.reload()

    def set_location(self, record):
        self.location = record
        self.reveal.set_visible(self.tab in ("basic", "files"))
        self.reveal.set_sensitive(bool(record))
        self.path.set_visible(bool(record))
        text = display(record["path"]) if record else ""
        self.path.set_text(text)
        self.path.set_tooltip_text(text)

    def choose_file(self, *_):
        if self.tab == "files":
            self.set_location(self.items.selected())

    def reveal_file(self, *_):
        if not self.location:
            return
        self.status.set_text("正在核对文件身份…")
        self.reader.read({"kind": "reveal", "record": self.location}, self.launch)

    def launch(self, reply):
        if "error" in reply:
            self.status.set_text(reply["error"])
            return
        try:
            child = Gio.Subprocess.new(
                reply["argv"], Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
            )
        except GLib.Error:
            self.status.set_text("无法启动 Sky Harbor")
            return
        self.status.set_text("已发送定位请求，请在 Sky Harbor 中核对")

        def finished(proc, result):
            try:
                proc.wait_check_finish(result)
            except GLib.Error:
                if self.app.inspector is self:
                    self.status.set_text("Sky Harbor 未能完成定位，请检查版本和文件权限")

        child.wait_check_async(None, finished)

    def reload(self, *_):
        self.reader.stop()
        self.data = {}
        self.set_location(None)
        self.items.update([], str)
        self.groups.update([])
        self.hint.set_text(NOTES[self.tab])
        self.panel.set_visible(self.tab in ("basic", "memory"))
        self.items.widget.set_visible(not self.panel.get_visible())
        frame = self.app.table.latest
        self.task = next(
            (p for p in frame["processes"] if (frame["boot"], p["pid"], p["start"]) == self.key), None
        )
        if not self.task:
            self.status.set_text("原进程已退出或不可见，无法重新读取")
            return
        self.started = started_at(frame, self.task)
        self.title.set_text(f"{self.task['name']}   ·   {self.task['pid']}")
        self.status.set_text("正在读取…")
        self.reader.read({"kind": self.tab, "key": self.key}, self.show)

    def show(self, data):
        if "error" in data:
            self.status.set_text(data["error"])
            return
        self.data = data
        binary = self.app.table.binary
        p = self.task
        note = "  ·  ".join(dict.fromkeys(data.get("warnings", ())))
        self.status.set_text("快照 " + stamp(data["time"]) + ("   ·   " + note if note else ""))
        if self.tab == "basic":
            self.set_location(data.get("executable"))
            rates = p.get("io_rates") or {}
            io = p.get("io") or {}
            info = [
                ("用户", data.get("user", "—"), "UID " + str(data.get("uid", "—"))),
                ("启动时间", self.started, f"启动标识 {p['start']} ticks"),
                (
                    "运行状态",
                    STATES.get(p["state"], p["state"]),
                    f"父 PID {p['parent']}    ·    {p['threads']} 线程",
                ),
                ("CPU", percent(p["cpu"]), f"Nice {p['nice']}"),
                ("常驻内存", size(p["rss"], binary), "虚拟内存  " + size(p["virtual_bytes"], binary)),
                (
                    "交换量",
                    size(data.get("VmSwap"), binary),
                    "匿名页  " + size(data.get("RssAnon"), binary),
                ),
                ("应用单元", (p.get("scope") or "归属未知").split("/")[-1], "按系统分组"),
            ]
            if member := p.get("gallery"):
                info.append(("应用线索", task_name(p), f"主程序 PID {member['pid']} · 根据本机入口及父子关系识别"))
            io_rows = []
            for key, title in (
                ("logical_read", "逻辑读取"),
                ("logical_write", "逻辑写入"),
                ("read", "存储读取"),
                ("write", "存储写入"),
            ):
                total = "累计 " + size(io.get(key), binary)
                if p.get("io_error") == "denied":
                    total = "权限不足"
                io_rows.append((title, speed(rates.get(key), binary), total))
            self.groups.update([("进程", info), ("读写速率与累计量", io_rows)])
        elif self.tab == "memory":
            mem = data["memory"]
            rows = [
                (name, size(mem.get(field), binary), description)
                for field, name, description in (
                    ("Rss", "RSS", "当前驻留"),
                    ("Pss", "PSS", "共享页按比例分摊"),
                    ("uss", "USS 估算", "不含单列的大页"),
                    ("shared", "共享项", "Shared_Clean + Shared_Dirty"),
                    ("Private_Clean", "私有干净页", "Private_Clean"),
                    ("Private_Dirty", "私有脏页", "Private_Dirty"),
                    ("Private_Hugetlb", "私有大页", "Private_Hugetlb"),
                    ("Shared_Hugetlb", "共享大页", "Shared_Hugetlb"),
                    ("Swap", "交换量", "Swap"),
                    ("SwapPss", "交换分摊", "SwapPss"),
                )
            ]
            self.groups.update([("精细内存快照", rows)])
        elif self.tab == "files":
            self.items.update(data["files"], lambda r: f"FD {r['fd']}     {display(r['path'])}")
        else:
            self.items.update(
                data["connections"],
                lambda r: (
                    f"{r['protocol']}    {r['local']}    →    {r['peer']}    {r['state']}   ·   FD {', '.join(map(str, r['fds']))}"
                ),
            )
        if self.tab in ("files", "connections"):
            self.status.set_text(f"可见 {len(self.items.items)} 项   ·   " + self.status.get_text())


class Owners:
    def __init__(self, app, path):
        self.app = app
        self.window, content = sheet(app, "查找占用者 · Sky Insight", 720, 460)
        self.reader = Reader("details.py", timeout=6)
        self.window.connect("close-request", self.close)
        content.append(label("查找文件占用者", "title"))
        content.append(label(display(path), "cell", ellipsize=Pango.EllipsizeMode.MIDDLE, selectable=True))
        content.append(
            label(
                "按设备和 inode 检查当前打开的描述符。仅列可见进程，不代表持有文件锁或覆盖所有映射。",
                "caption",
                wrap=True,
            )
        )
        self.items = PickList()
        content.append(self.items.widget)
        self.status = label("正在查找…", "muted", wrap=True)
        content.append(self.status)
        self.window.present()
        self.reader.read({"kind": "owners", "path": path}, self.show)

    def show(self, data):
        if "error" in data:
            self.status.set_text(data["error"])
            return
        self.items.update(
            data["owners"], lambda r: f"{r['name']}    ·    PID {r['pid']}    ·    {r['count']} 个描述符"
        )
        self.status.set_text(
            f"找到 {len(data['owners'])} 个进程    检查 {data['scanned']} 个    无权限 {data['denied']} 个    变化或不可读 {data['changed']} 个"
            + ("    已达扫描上限" if data["truncated"] else "")
        )

    def close(self, *_):
        self.reader.stop()
        if self.app.owners is self:
            self.app.owners = None
        return False
