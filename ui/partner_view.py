"""Explicit, read-only session snapshots and one-shot desktop navigation."""

import os

from gi.repository import GLib, Gtk, Pango
from inspection import PickList
from jobs import Reader
from model import percent, size
from partners import (
    EXPIRES_MS,
    SOURCES,
    STATES,
    TASKS,
    clock_ms,
    provider,
    providers,
    verified_members,
)
from widgets import box, button, label

NOTES = {
    "mirror": "查看工作区、格位和卡片。定位可能切换工作区或显示隐藏窗口，仅在点击时请求。",
    "harbor": "可在进程详情中选中文件并定位到 Harbor。查找占用者请使用进程表的文件查找。",
    "gallery": "没有任务接口时，仍可在应用与进程中搜索 Gallery，在历史中搜索“解码器”。",
    "modules": "仅显示服务提供的模块、来源和状态。安装和卸载请在模块管理器中完成。",
}
CATALOGUE = "只读查询 Gallery 的系统包和个人选择。前往 Gallery 后按 Ctrl+, 打开“格式与组件”。"


def summary(item):
    if "package" in item:
        version = item["version"] or "—"
        return f"{item['title']}    ·    {item['status']}    ·    {version}    ·    {item['package']}"
    if "state" in item:
        return f"{item['id']}    ·    {item['version']}    ·    {SOURCES[item['source']]}    ·    {STATES[item['state']]}"
    if "slot" in item:
        state = "可见" if item["visible"] else "隐藏"
        return (
            f"{state}    ·    工作区 {item['workspace']}  第 {item['slot']} 格    ·    "
            f"卡片 {item['card']}    ·    {item['app']}    ·    窗口 {item['id']}"
        )
    total = item["total"] or "未知"
    return (
        f"{TASKS[item['operation']]}    ·    已完成 {item['done']} / {total} 项    ·    任务 {item['id']}"
    )


class DesktopLinks:
    def __init__(self, app):
        self.app = app
        self.reader = Reader("partner_job.py", timeout=3)
        self.data = None
        self.catalogue = False
        self.sending = False
        self.timer = None
        self.members = {}
        self.shared = set()
        self.widget = box(True, 12, "content")
        heading = box()
        heading.append(label("Sky 联动", "title", hexpand=True))
        self.picker = Gtk.DropDown.new_from_strings(["Sky " + provider(k).name for k in providers()])
        self.picker.connect("notify::selected", self.reload)
        heading.append(self.picker)
        self.refresh = button("重新读取", self.reload, icon="view-refresh-symbolic")
        heading.append(self.refresh)
        self.widget.append(heading)
        description = box()
        self.note = label("", "caption", wrap=True, hexpand=True)
        description.append(self.note)
        self.components = button("读取 Gallery 组件", self.toggle_catalogue)
        self.components.set_visible(False)
        description.append(self.components)
        self.widget.append(description)
        self.status = label("", wrap=True, selectable=True, max_width_chars=70)
        self.widget.append(self.status)
        self.list = PickList()
        self.list.selection.connect("notify::selected", self.update)
        self.widget.append(self.list.widget)
        panel = box(True, 6, "surface")
        panel.add_css_class("history-panel")
        self.title = label("", "section-title", ellipsize=Pango.EllipsizeMode.MIDDLE)
        panel.append(self.title)
        self.details = label("", selectable=True, wrap=True, max_width_chars=70)
        panel.append(self.details)
        tools = box()
        self.open = button("定位窗口", self.navigate)
        tools.append(self.open)
        self.count = label("", "caption", wrap=True, hexpand=True)
        tools.append(self.count)
        panel.append(tools)
        self.widget.append(panel)
        self.widget.append(
            label(
                "仅按需读取本地信息。离开此页清空列表，联动内容不写入历史或报告。",
                "caption",
                wrap=True,
            )
        )
        self.update()

    @property
    def kind(self):
        return providers()[self.picker.get_selected()]

    def clear(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
        self.data = None
        self.members, self.shared = {}, set()
        self.count.set_text("")
        self.list.update([], summary)
        self.update()

    def close(self):
        self.reader.stop()
        self.sending = False
        self.catalogue = False
        self.clear()
        self.picker.set_sensitive(True)
        self.refresh.set_sensitive(True)

    def toggle_catalogue(self, *_):
        if self.kind == "gallery" and self.app.current_page == "links":
            self.catalogue = not self.catalogue
            self.reload()

    def reload(self, source=None, *_):
        if self.sending or self.app.current_page != "links":
            return
        if source is self.picker or self.kind != "gallery":
            self.catalogue = False
        self.clear()
        kind = self.kind
        self.components.set_visible(kind == "gallery")
        title = "返回任务列表" if self.catalogue else "读取 Gallery 组件"
        self.components.set_label(title)
        self.components.set_tooltip_text(title)
        self.components.update_property([Gtk.AccessibleProperty.LABEL], [title])
        if self.catalogue:
            from gallery_catalogue import snapshot

            self.note.set_text(CATALOGUE)
            self.status.set_text("正在读取 Gallery 组件…")
            self.reader.read_task(snapshot, self.loaded)
            return
        self.note.set_text(NOTES[kind])
        self.status.set_text("正在核对当前会话和接口版本…")
        self.reader.read({"provider": kind}, self.loaded)

    def loaded(self, result):
        if "error" in result:
            self.status.set_text(result["error"])
            return
        self.data = result
        items = result["items"]
        self.list.update(items, summary)
        if self.catalogue:
            installed = sum(item["version"] is not None for item in items)
            source = f"Gallery {result['core']}    ·    已安装 {installed} / {len(items)} 个组件"
        else:
            source = f"接口版本 1    ·    已读取 {len(items)} 项"
        self.status.set_text(f"{source}。列表为查询时的快照，30 秒后需刷新。")
        self.timer = GLib.timeout_add(500, self.check_age)
        self.sampled()

    def check_age(self):
        if self.current():
            return GLib.SOURCE_CONTINUE
        self.timer = None
        self.clear()
        if not self.sending:
            self.status.set_text("联动快照已过期，请重新读取。")
        return GLib.SOURCE_REMOVE

    def sampled(self):
        if not self.data:
            return
        if self.kind != "modules" and not self.catalogue:
            frame = self.app.table.latest if self.app.samples_current() else None
            self.members, self.shared = verified_members(
                self.data["items"], self.data["session"][1], frame, os.geteuid()
            )
            self.count.set_text(
                f"已核对 {len(self.members)} 个独立进程，共享 {len(self.shared)} 个。每个进程只计一次。"
            )
        self.update()

    def update(self, *_):
        selected = self.list.selected()
        self.open.set_visible(self.kind in ("mirror", "modules"))
        action = "定位窗口" if self.kind == "mirror" else "前往模块管理"
        self.open.set_label(action)
        self.open.update_property([Gtk.AccessibleProperty.LABEL], [action])
        self.open.set_tooltip_text("仅向本次查询的会话服务发送定位请求")
        allowed = bool(self.data and self.data["navigate"] and not self.sending and selected)
        self.title.set_text(summary(selected) if selected else "选择一项查看详情")
        if not selected:
            detail = (
                "个人选择与安装状态分开显示。此查询不验证解码能力。" if self.catalogue else NOTES[self.kind]
            )
        elif self.catalogue:
            choice = "已选用" if selected["selected"] else "未选用"
            origin = "系统软件包" if selected["version"] else "未登记安装"
            detail = (
                f"{selected['package']}    ·    {origin}    ·    个人设置{choice}。本次未验证解码能力。"
            )
        elif self.kind == "modules":
            detail = "模块信息来自当前会话服务，未在本地另行核实软件包签名。"
        else:
            key = selected["pid"], selected["start"]
            task = self.members.get(key)
            if task:
                scope = "应用共享，不分摊到窗口或任务" if key in self.shared else "整个进程"
                detail = (
                    f"PID {key[0]}    ·    CPU {percent(task.get('cpu'))}    ·    "
                    f"RSS {size(task.get('rss'), self.app.table.binary)}    ·    {scope}"
                )
            else:
                allowed = False
                detail = "本次采样无法核对同一用户的进程身份，无法关联资源或定位。"
        if selected and self.data and self.kind in ("modules", "mirror") and not self.data["navigate"]:
            detail += " 当前服务仅支持查询。"
        self.details.set_text(detail)
        self.open.set_sensitive(allowed)

    def navigate(self, *_):
        if not self.data or self.sending:
            return
        if not self.current():
            self.clear()
            self.status.set_text("联动快照已过期，请重新读取。")
            return
        self.sampled()
        if not self.open.get_sensitive():
            return
        selection = {key: self.data[key] for key in ("session", "at_ms")}
        selection["item"] = self.list.selected()
        self.sending = True
        self.picker.set_sensitive(False)
        self.refresh.set_sensitive(False)
        self.open.set_sensitive(False)
        self.status.set_text("正在核对所选对象…")
        self.reader.read({"provider": self.kind, "selection": selection}, self.finished)

    def current(self):
        return self.data is not None and 0 <= clock_ms() - self.data["at_ms"] < EXPIRES_MS

    def finished(self, reply):
        self.sending = False
        self.clear()
        self.picker.set_sensitive(True)
        self.refresh.set_sensitive(True)
        if reply.get("opened"):
            self.status.set_text("对端已确认定位请求。需要再次定位时请重新读取。")
        else:
            self.status.set_text(reply.get("error", "无法确认结果，请先查看桌面。不会自动重发。"))
