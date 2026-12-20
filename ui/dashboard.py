"""Profile editor and independent native monitor windows."""

from copy import deepcopy
from threading import Thread

from gi.repository import Gdk, GLib, Gtk
from history import METRICS
from layouts import (
    MAX_PROFILES,
    MAX_WINDOWS,
    RATES,
    LayoutError,
    LayoutFile,
    card,
    defaults,
    move,
)
from screen import Board, Screen, monitors
from widgets import box, button, label


class Dashboard:
    def __init__(self, app):
        self.app = app
        self.file = LayoutFile()
        self.data = defaults()
        self.windows = []
        self.outputs = Gdk.Display.get_default().get_monitors()
        self.output_handlers = {}
        self.pending_output_change = None
        self.change_id = self.outputs.connect("items-changed", self.changed_outputs)
        self.busy = True
        self.closed = False
        self.index = 0
        self.widget = box(True, 12, "content")
        head = box()
        head.append(label("监控屏", "title", hexpand=True))
        self.profiles = Gtk.DropDown.new_from_strings([])
        self.profile_names = ()
        self.profiles.connect("notify::selected", self.change_profile)
        head.append(self.profiles)
        head.append(button("复制为新布局", self.duplicate, icon="list-add-symbolic"))
        head.append(button("删除当前布局", self.remove, icon="user-trash-symbolic"))
        self.save_button = button("保存布局", self.save)
        self.save_button.add_css_class("suggested-action")
        head.append(self.save_button)
        self.widget.append(head)
        self.body = box(True, 12)
        self.widget.append(Gtk.ScrolledWindow(child=self.body, hexpand=True, vexpand=True))
        actions = box()
        self.outputs_picker = Gtk.DropDown.new_from_strings(["当前显示器"])
        self.outputs_picker.connect("notify::selected", self.set_output)
        self.outputs_picker.set_tooltip_text("选择全屏显示器。窗口模式的位置由桌面决定。")
        actions.append(self.outputs_picker)
        for text, kind in (("新窗口", "window"), ("独立全屏", "fullscreen"), ("迷你窗", "mini")):
            actions.append(button(text, lambda _, mode=kind: self.open(mode)))
        actions.append(box(hexpand=True))
        actions.append(button("关闭监控屏", self.close_windows))
        self.body.append(actions)
        self.board = Board(self, self.profile, editable=True)
        self.body.append(self.board.widget)
        panel = box(True, 10, "surface")
        panel.add_css_class("history-panel")
        self.body.append(panel)
        first = box()
        first.append(label("编辑卡片", "section-title"))
        self.cards = Gtk.DropDown.new_from_strings([])
        self.cards.connect("notify::selected", self.change_card)
        first.append(self.cards)
        first.append(button("前移", lambda _: self.reorder(self.index, self.index - 1),
                            icon="go-previous-symbolic"))
        first.append(button("后移", lambda _: self.reorder(self.index, self.index + 1),
                            icon="go-next-symbolic"))
        first.append(button("移除所选卡片", self.remove_card, icon="list-remove-symbolic"))
        self.add_picker = Gtk.DropDown.new_from_strings([s[0] for s in METRICS.values()])
        first.append(box(hexpand=True))
        first.append(self.add_picker)
        first.append(button("添加指标", self.add_card, icon="list-add-symbolic"))
        panel.append(first)
        second = box()
        self.mode = Gtk.DropDown.new_from_strings(["曲线与数字", "仅数字"])
        self.dimensions = Gtk.DropDown.new_from_strings(["标准", "横向两格", "纵向两格", "四格"])
        self.colour = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(title="卡片颜色", with_alpha=False))
        self.colour.set_tooltip_text("设置当前卡片的数值和曲线颜色")
        self.mode.connect("notify::selected", self.style)
        self.dimensions.connect("notify::selected", self.style)
        self.colour.connect("notify::rgba", self.style)
        for w in (self.mode, self.dimensions, self.colour):
            second.append(w)
        second.append(label("拖动卡片调整顺序，也可以使用前移和后移。", "caption", wrap=True, hexpand=True))
        panel.append(second)
        panel.append(Gtk.Separator())
        prefs = box()
        self.name = Gtk.Entry(max_length=32, placeholder_text="布局名称", hexpand=True)
        self.name.set_tooltip_text("输入新名称后按回车或保存布局")
        self.name.connect("activate", self.rename)
        self.rate = Gtk.DropDown.new_from_strings([f"{n} 秒" for n in RATES])
        self.rate.connect("notify::selected", self.settings)
        self.opacity = Gtk.SpinButton.new_with_range(35, 100, 5)
        self.opacity.connect("value-changed", self.settings)
        for w in (self.name, label("刷新", "muted"), self.rate, label("不透明度 %", "muted"), self.opacity):
            prefs.append(w)
        panel.append(prefs)
        self.restore = Gtk.CheckButton(label="下次正常启动时恢复保存的监控窗口")
        panel.append(self.restore)
        panel.append(label("刷新不快于采样。迷你窗显示布局前两项。置顶、透明及指定屏幕全屏取决于桌面支持。"
                           "显示器按接口匹配，更换屏幕或接口后请重新核对。", "caption", wrap=True))
        self.message = label("正在读取本地布局…", "caption", wrap=True)
        self.widget.append(self.message)
        self.widget.set_sensitive(False)
        try:
            Thread(target=self.load, name="sky-screens-load", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            self.ready(defaults(), "无法启动布局读取。本次使用默认布局，未覆盖原文件。")

    @property
    def profile(self):
        return self.data["profiles"][self.data["selected"]]

    def load(self):
        try:
            value, error = self.file.load(), None
        except (OSError, LayoutError) as exc:
            value, error = defaults(), str(exc) if isinstance(exc, LayoutError) else "布局文件不可读，已使用默认布局。"
        GLib.idle_add(self.ready, value, error)

    def ready(self, data, error):
        if self.closed:
            return
        self.data = data
        self.widget.set_sensitive(True)
        self.save_button.set_sensitive(self.file.loaded)
        self.busy = False
        self.restore.set_active(data["restore"])
        self.reset()
        self.message.set_text(error or "点击卡片即可编辑，保存时会一并记住当前各窗口的布局。")
        if data["restore"]:
            for index, mode in data["windows"]:
                self.open(mode, data["profiles"][index])

    def reset(self, index=0):
        self.busy = True
        # Replacing the model inside notify::selected queues another notify,
        # including after this method returns. Switch profiles in place.
        names = tuple(p["name"] for p in self.data["profiles"])
        if names != self.profile_names:
            self.profiles.set_model(Gtk.StringList.new(names))
            self.profile_names = names
        self.profiles.set_selected(self.data["selected"])
        p = self.profile
        self.name.set_text(p["name"])
        self.rate.set_selected(RATES.index(p["refresh"]))
        self.opacity.set_value(p["opacity"])
        self.cards.set_model(Gtk.StringList.new([METRICS[c["metric"]][0] for c in p["cards"]]))
        self.board.profile = p
        self.board.rebuild()
        self.busy = False
        self.select(index)
        self.changed_outputs()
        self.sync()

    def select(self, index):
        if self.busy or not 0 <= index < len(self.profile["cards"]):
            return
        self.busy = True
        self.index = index
        self.cards.set_selected(index)
        item = self.profile["cards"][index]
        self.mode.set_selected(int(item["view"] == "number"))
        self.dimensions.set_selected((item["h"] - 1) * 2 + item["w"] - 1)
        colour = Gdk.RGBA()
        colour.parse(item["colour"])
        self.colour.set_rgba(colour)
        self.mark()
        self.busy = False

    def mark(self):
        for i, tile in enumerate(self.board.tiles):
            if i == self.index:
                tile.widget.add_css_class("editing")
            else:
                tile.widget.remove_css_class("editing")

    def rename(self, *_):
        name = self.name.get_text().strip()
        if (not name or not name.isprintable() or any(
                p is not self.profile and p["name"].casefold() == name.casefold() for p in self.data["profiles"])):
            self.message.set_text("请输入未使用的布局名称。")
            return False
        if name != self.profile["name"]:
            self.profile["name"] = name
            self.reset(self.index)
        return True

    def change_profile(self, picker, *_):
        selected = picker.get_selected()
        if not self.busy and selected != self.data["selected"] and selected < len(self.data["profiles"]):
            self.data["selected"] = selected
            self.reset()

    def change_card(self, picker, *_):
        if not self.busy:
            self.select(picker.get_selected())

    def duplicate(self, *_):
        profiles = self.data["profiles"]
        if len(profiles) >= MAX_PROFILES:
            self.message.set_text(f"最多保存 {MAX_PROFILES} 套布局。")
            return
        copy = deepcopy(self.profile)
        names = {p["name"] for p in profiles}
        copy["name"] = next(f"布局 {n}" for n in range(1, MAX_PROFILES + 2) if f"布局 {n}" not in names)
        profiles.append(copy)
        self.data["selected"] = len(profiles) - 1
        self.reset()
        self.name.grab_focus()
        self.name.select_region(0, -1)

    def remove(self, *_):
        p = self.profile
        if len(self.data["profiles"]) <= 1 or any(w.profile is p for w in self.windows):
            self.message.set_text("请至少保留一套布局，并先关闭使用该布局的监控窗口。")
            return
        dialog = Gtk.AlertDialog(message=f"移除布局“{p['name']}”？", detail="保存布局后生效。不会删除任何采样记录。")
        dialog.set_buttons(["取消", "移除"])
        dialog.set_default_button(0)
        dialog.set_cancel_button(0)

        def confirm(box_, result):
            try:
                if box_.choose_finish(result) == 1 and not self.closed and self.profile is p:
                    self.data["profiles"].pop(self.data["selected"])
                    self.data["selected"] = 0
                    self.reset()
            except GLib.Error:
                return

        dialog.choose(self.app.window, None, confirm)

    def add_card(self, *_):
        metric = tuple(METRICS)[self.add_picker.get_selected()]
        cards = self.profile["cards"]
        for index, item in enumerate(cards):
            if item["metric"] == metric:
                self.select(index)
                self.message.set_text("该指标已在布局中，已选中对应卡片。")
                return
        cards.append(card(metric, len(cards)))
        self.reset(len(cards) - 1)

    def remove_card(self, *_):
        if len(self.profile["cards"]) > 1:
            self.profile["cards"].pop(self.index)
            self.reset(max(0, self.index - 1))
        else:
            self.message.set_text("至少保留一张卡片。")

    def reorder(self, source, target, nonce=None):
        if self.closed or (nonce is not None and nonce != self.board.nonce):
            return GLib.SOURCE_REMOVE
        if 0 <= target < len(self.profile["cards"]):
            move(self.profile, source, target)
            self.reset(target)
        return GLib.SOURCE_REMOVE

    def style(self, *_):
        if self.busy:
            return
        item = self.profile["cards"][self.index]
        rgba = self.colour.get_rgba()
        index = self.dimensions.get_selected()
        item.update(w=1 + index % 2, h=1 + index // 2,
                    view="number" if self.mode.get_selected() else "graph",
                    colour="#" + "".join(f"{round(v*255):02x}" for v in (rgba.red, rgba.green, rgba.blue)))
        self.board.rebuild()
        self.mark()
        self.sync()

    def settings(self, *_):
        if not self.busy:
            self.profile.update(opacity=self.opacity.get_value_as_int(), refresh=RATES[self.rate.get_selected()])
            self.sync()

    def queue_output_change(self, *_):
        # Wayland advertises an output before the connector and mode arrive.
        # Coalesce these property updates to avoid fullscreen request loops.
        if not self.closed and not self.pending_output_change:
            self.pending_output_change = GLib.idle_add(self.update_output_names)

    def update_output_names(self):
        self.pending_output_change = None
        self.changed_outputs()
        return GLib.SOURCE_REMOVE

    def changed_outputs(self, *_):
        if self.closed:
            return
        current_set = set(self.outputs)
        for monitor in self.output_handlers.keys() - current_set:
            for handler in self.output_handlers.pop(monitor):
                monitor.disconnect(handler)
        for monitor in current_set - self.output_handlers.keys():
            self.output_handlers[monitor] = [
                monitor.connect("notify::" + prop, self.queue_output_change)
                for prop in ("connector", "geometry", "valid")
            ]
        previous = self.busy
        self.busy = True
        outputs = monitors(self.outputs)
        current = self.profile["monitor"]
        self.output_ids = ["", *outputs]
        names = ["当前显示器"] + [f"{k}  ·  {m.get_geometry().width} × {m.get_geometry().height}"
                                  for k, m in outputs.items()]
        if current not in self.output_ids:
            self.output_ids.append(current)
            names.append(f"{current}  ·  已断开")
        self.outputs_picker.set_model(Gtk.StringList.new(names))
        self.outputs_picker.set_selected(self.output_ids.index(current))
        self.busy = previous
        for screen in self.windows:
            screen.reconcile()

    def set_output(self, picker, *_):
        if self.busy or picker.get_selected() >= len(self.output_ids):
            return
        self.profile["monitor"] = self.output_ids[picker.get_selected()]
        for screen in self.windows:
            if screen.profile is self.profile:
                screen.reconcile()

    def sync(self):
        for screen in self.windows:
            if screen.profile is self.profile:
                screen.sync()

    def open(self, mode, profile=None):
        if len(self.windows) >= MAX_WINDOWS:
            self.message.set_text(f"最多同时打开 {MAX_WINDOWS} 个监控窗口。")
            return
        self.windows.append(Screen(self, profile or self.profile, mode))
        self.message.set_text(f"已打开 {len(self.windows)} 个独立窗口，共享一份采样。")

    def present(self):
        self.app.open_page("dashboard")
        self.app.window.present()

    def save(self, *_):
        if not self.rename() or not self.save_button.get_sensitive():
            return
        self.data["restore"] = self.restore.get_active()
        profiles = self.data["profiles"]
        self.data["windows"] = [[profiles.index(w.profile), w.mode] for w in self.windows]
        data = deepcopy(self.data)
        self.save_button.set_sensitive(False)
        finish = self.app.writes.begin("监控屏布局")

        def work():
            message = None
            try:
                self.file.save(data)
            except (OSError, LayoutError) as error:
                message = str(error) if isinstance(error, LayoutError) else "保存失败，请检查配置目录权限和空间。"
            GLib.idle_add(self.saved, finish, message)

        try:
            Thread(target=work, name="sky-screens-save", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            self.saved(finish, "无法启动保存任务，请稍后再试。")

    def saved(self, finish, message):
        finish(message)
        if not self.closed:
            self.save_button.set_sensitive(True)
            self.message.set_text(message or "已保存布局和当前窗口设置。")

    def refresh(self, *, force=False):
        if self.app.current_page == "dashboard":
            self.board.resize(self.widget.get_width() - 24)
            self.mark()
            self.board.update(force=force)
        for screen in self.windows:
            screen.board.update(force=force)

    def close_windows(self, *_):
        for screen in tuple(self.windows):
            screen.window.close()

    def close(self):
        self.closed = True
        self.outputs.disconnect(self.change_id)
        if self.pending_output_change:
            GLib.source_remove(self.pending_output_change)
        for monitor, handlers in self.output_handlers.items():
            for handler in handlers:
                monitor.disconnect(handler)
        self.output_handlers.clear()
        self.close_windows()
