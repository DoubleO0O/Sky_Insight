"""Service and XDG autostart views share the same explicit confirmation flow."""

from gi.repository import Gio, GLib, Gtk, Pango
from inspection import PickList
from jobs import Reader
from services import actions
from widgets import box, button, label

SCOPES = ("user", "system", "desktop")
LABELS = ("用户服务", "系统服务", "桌面自启动")
VERBS = {
    "start": "启动",
    "stop": "停止",
    "restart": "重启",
    "enable": "启用自启",
    "disable": "禁用自启",
    "restore": "还原配置",
}
STATES = {
    "active": "运行中",
    "inactive": "未运行",
    "failed": "失败",
    "activating": "启动中",
    "deactivating": "停止中",
    "reloading": "重新载入中",
}
MODES = {
    "enabled": "自启已启用",
    "disabled": "自启已禁用",
    "static": "静态依赖",
    "enabled-runtime": "临时启用",
    "masked": "已屏蔽",
    "alias": "别名",
    "generated": "自动生成",
    "indirect": "间接启用",
    "unknown": "未确认自启状态",
}


def summary(item):
    if item["scope"] == "desktop":
        mode = {True: "已启用", False: "已禁用", None: "状态未知"}[item["enabled"]]
        return f"{mode}    {item['title']}    ·    {item['name']}"
    state = STATES.get(item["state"], item["state"])
    mode = MODES.get(item["file"], item["file"])
    return f"{state}    {mode}    ·    {item['name']}    {item['description']}"


def describe(item):
    if item["scope"] == "desktop":
        state = item["reason"] or "下次登录时由支持 XDG 自启动的桌面处理"
        return f"{item['source']}配置    ·    {state}"
    result = item["result"] or "暂无执行结果"
    status = item["status"]
    detail = f"状态码 {status}" if status is not None else "尚未载入"
    text = (
        f"{item['description']}    ·    {item['sub']}    ·    {result}    ·    {detail}"
    )
    if item.get("changed"):
        text += "\n服务配置已改变或无法完整核对，暂时只读。请检查配置后重新载入。"
    elif item.get("install_blocked"):
        text += "\n自启设置可能影响其他单元或受保护的别名，无法单独调整自启。"
    return text


def available(item):
    if not item:
        return ()
    if item["scope"] != "desktop":
        return actions(item)
    if item["protected"]:
        return ()
    if item["restore"]:
        return ("restore",)
    return ("disable" if item["enabled"] else "enable",)


class Management:
    def __init__(self, app):
        self.app = app
        self.reader = Reader("unit_job.py", timeout=7)
        self.writer = Reader("unit_job.py", timeout=44)
        self.items = []
        self.current = None
        self.dialog = None
        self.busy = False
        self.started = False
        self.widget = box(True, 12, "content")
        heading = box()
        heading.append(label("服务与启动", "title", hexpand=True))
        self.picker = Gtk.DropDown.new_from_strings(LABELS)
        self.picker.connect("notify::selected", self.reload)
        heading.append(self.picker)
        self.refresh = button("重新载入", self.reload, icon="view-refresh-symbolic")
        heading.append(self.refresh)
        self.widget.append(heading)
        self.hint = label("", "caption", wrap=True)
        self.widget.append(self.hint)
        filters = box()
        self.search = Gtk.SearchEntry(
            placeholder_text="搜索服务、应用或说明", hexpand=True
        )
        self.search.connect("search-changed", self.filter)
        filters.append(self.search)
        self.filter_by = Gtk.DropDown.new_from_strings(
            ["全部", "正在运行", "启动失败", "自启已启用", "自启已禁用"]
        )
        self.filter_by.connect("notify::selected", self.filter)
        filters.append(self.filter_by)
        self.widget.append(filters)
        self.list = PickList()
        self.list.selection.connect("notify::selected", self.select)
        self.widget.append(self.list.widget)
        panel = box(True, 6, "surface")
        panel.add_css_class("history-panel")
        self.title = label(
            "选择一项查看详情", "section-title", ellipsize=Pango.EllipsizeMode.END
        )
        self.detail = label("", wrap=True, selectable=True, max_width_chars=70)
        self.detail.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        panel.append(self.title)
        panel.append(self.detail)
        self.tools = box()
        self.buttons = {}
        for verb, text in VERBS.items():
            control = button(text, lambda _, action=verb: self.confirm(action))
            self.buttons[verb] = control
            self.tools.append(control)
        panel.append(self.tools)
        self.widget.append(panel)
        self.message = label("", "caption", wrap=True)
        self.widget.append(self.message)
        self.update()

    @property
    def scope(self):
        return SCOPES[self.picker.get_selected()]

    def show(self):
        if not self.started:
            self.reload()

    def update(self):
        locked = self.busy or self.dialog is not None
        for w in (
            self.picker,
            self.list.view,
            self.search,
            self.filter_by,
            self.refresh,
        ):
            w.set_sensitive(not locked)
        allowed = available(self.current)
        for verb, control in self.buttons.items():
            control.set_visible(verb in allowed)
            control.set_sensitive(not locked and verb in allowed)
        self.tools.set_visible(bool(allowed))

    def status(self, text, error=False):
        self.message.set_text(text)
        if error:
            self.message.add_css_class("warning")
        else:
            self.message.remove_css_class("warning")

    def reload(self, *_):
        if self.busy:
            return
        self.started = True
        self.current = None
        self.items = []
        self.filter_by.set_selected(0)
        self.filter_by.set_visible(self.scope != "desktop")
        self.filter()
        self.hint.set_text(
            {
                "user": "仅当前用户的 systemd 服务。运行状态和是否在登录时启动分别显示。",
                "system": "系统服务可能影响所有用户。关键服务受保护，变更可能需要系统授权。",
                "desktop": "只修改个人 XDG 登录配置，保留原始内容。可还原后再调整，当前进程不受影响。",
            }[self.scope]
        )
        self.status("正在读取…")
        self.reader.read({"method": "list", "scope": self.scope}, self.loaded)

    def loaded(self, result):
        if "error" in result:
            self.status(result["error"], True)
            return
        self.items = result["items"]
        self.filter()

    def filter(self, *_):
        if self.busy:
            return
        self.current = None
        word = self.search.get_text().strip().casefold()
        mode = self.filter_by.get_selected()
        matches = []
        for r in self.items:
            if word and word not in summary(r).casefold():
                continue
            if (
                mode
                and (r.get("state") if mode < 3 else r.get("file"))
                != ("", "active", "failed", "enabled", "disabled")[mode]
            ):
                continue
            matches.append(r)
        self.list.update(matches, summary)
        self.title.set_text("选择一项查看详情")
        self.detail.set_text("")
        self.status(f"显示 {len(matches)} 项    ·    状态按需读取，可手动刷新")
        self.update()

    def select(self, *_):
        self.current = None
        self.update()
        row = self.list.selected()
        if not row:
            return
        self.title.set_text(row["name"])
        self.title.set_tooltip_text(row["name"])
        self.detail.set_text("正在核对当前状态…")
        if self.scope == "desktop":
            self.details({"item": row})
        else:
            self.reader.read(
                {"method": "detail", "scope": self.scope, "name": row["name"]},
                self.details,
            )

    def details(self, result):
        if "error" in result:
            self.detail.set_text(result["error"])
            return
        item = result["item"]
        row = self.list.selected()
        if not row or row["name"] != item["name"] or item["scope"] != self.scope:
            return
        self.current = item
        self.detail.set_text(describe(item))
        self.status(
            "执行前会再次核对目标，取消不会更改状态。"
            if available(item)
            else "此项受保护、正在变化或不支持直接管理。"
        )
        self.update()

    def confirm(self, action):
        current = self.current
        if self.busy or self.dialog or action not in available(current):
            return
        scope = LABELS[self.picker.get_selected()]
        if self.scope == "desktop":
            impact = "修改仅对当前用户的后续登录生效。"
            if action == "restore":
                impact += (current["restore_note"] or "还原将恢复原配置") + "。"
        elif action in ("enable", "disable"):
            impact = "修改服务的启用链接，可能关联依赖。运行中的服务不会因此重启。"
        else:
            impact = "可能影响依赖服务，导致连接断开或未保存内容丢失。请先保存工作。"
        if self.scope == "system":
            impact += " 此操作影响系统中的所有用户。"
        dialog = Gtk.AlertDialog(
            message=f"{VERBS[action]}？",
            detail=f"{scope}    ·    {current['name']}\n{summary(current)}\n\n{impact}",
        )
        dialog.set_buttons(["取消", VERBS[action]])
        dialog.set_default_button(0)
        dialog.set_cancel_button(0)
        self.dialog = Gio.Cancellable()
        self.update()
        dialog.choose(self.app.window, self.dialog, self.decide, (current, action))

    def decide(self, dialog, result, arguments):
        current, action = arguments
        self.dialog = None
        try:
            choice = dialog.choose_finish(result)
        except GLib.Error:
            choice = 0
        if (
            choice != 1
            or not self.app.window
            or self.app.transferring
            or current is not self.current
        ):
            self.update()
            return
        self.busy = True
        self.update()
        self.status("正在核对目标并申请操作，稍后将读取实际状态…")
        finish = self.app.writes.begin(
            "桌面自启动" if self.scope == "desktop" else "服务操作",
            wait_for_result=True,
        )

        def completed(result):
            error = result.get("error")
            item = result.get("item")
            if not error and not item:
                error = "未能读取操作后的状态。"
            if error:
                result = {"error": error}
                error += " 请刷新后核对实际状态，避免重复操作。"
            elif item.get("job") or (
                action in ("start", "restart", "stop") and item.get("state") == "failed"
            ):
                error = summary(item) + "。请刷新后核对实际状态，避免重复操作。"
            try:
                self.finished(result)
            finally:
                finish(error)

        try:
            self.writer.read(
                {
                    "method": "apply",
                    "scope": self.scope,
                    "expected": current,
                    "action": action,
                },
                completed,
            )
        except (RuntimeError, OSError, MemoryError):
            self.writer.stop()
            completed({"error": "未能启动操作，请检查可用资源。"})

    def finished(self, result):
        self.busy = False
        self.update()
        if not self.app.window:
            return
        if "error" in result:
            self.current = None
            self.status(result["error"] + " 请刷新后再操作。", True)
            self.update()
            return
        item = result["item"]
        self.items = [item if r["name"] == item["name"] else r for r in self.items]
        self.filter()
        self.status(
            "操作后读到    " + summary(item) + "    " + describe(item),
            item.get("state") == "failed",
        )

    def close(self):
        self.reader.stop()
        if self.dialog:
            self.dialog.cancel()
