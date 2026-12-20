"""Let local writes finish without blocking GTK or silently timing out."""

from gi.repository import Gdk, GLib, Gtk
from widgets import box, button, label


class PendingWrites:
    """Register and finish writes on the GTK thread. File I/O stays on workers."""

    def __init__(self, app):
        self.app = app
        self.active = {}
        self.required = set()
        self.timer = None
        self.prompt = None
        self.failed = False

    def begin(self, description, *, wait_for_result=False):
        token = object()
        self.active[token] = description
        if wait_for_result:
            self.required.add(token)
        if self.prompt and not self.failed:
            self.update()

        def finish(error=None):
            self.required.discard(token)
            if self.active.pop(token, None) is None or not self.app.window:
                return
            if self.failed or (self.timer is None and self.prompt is None):
                return
            if error:
                self.cancel()
                title = f"{description}结果待核对" if wait_for_result else f"{description}未保存"
                self.show(title, error)
            elif not self.active:
                self.cancel()
                self.app.window.close()
            elif self.prompt:
                self.update()

        return finish

    def defer_close(self):
        if self.prompt:
            self.prompt.present()
        elif not self.active:
            return False
        elif self.timer is None:
            self.app.options_button.popdown()
            self.app.controls.close()
            self.app.window.set_sensitive(False)
            self.timer = GLib.timeout_add(1200, self.show)
        return True

    def update(self):
        names = "、".join(dict.fromkeys(self.active.values()))
        if self.required:
            detail = f"正在处理{names}。需等待已确认的操作返回结果，请勿重复操作。"
        else:
            detail = f"正在保存{names}。现在关闭可能会丢失尚未写入的数据。"
        self.leave.set_visible(not self.required)
        if "登录设置" in self.active.values():
            detail += "下次登录可能继续使用原来的记录设置。"
        self.detail.set_text(detail)

    def show(self, title=None, error=None):
        self.timer = None
        self.failed = bool(error)
        self.app.window.set_sensitive(True)
        window = self.prompt = Gtk.Window(
            transient_for=self.app.window,
            modal=True,
            destroy_with_parent=True,
            title=title or ("等待操作结果" if self.required else "等待保存"),
            resizable=False,
        )
        window.add_css_class("insight")
        area = box(True, 16, "content")
        row = box()
        if not error:
            row.append(Gtk.Spinner(spinning=True))
        heading = "操作完成后会自动关闭" if self.required else "保存完成后会自动关闭"
        row.append(label(title or heading, "section-title"))
        area.append(row)
        self.detail = label(wrap=True, max_width_chars=32)
        if error:
            self.detail.set_text(error)
        area.append(self.detail)
        actions = box(homogeneous=True)
        stay = button("返回窗口", self.cancel)
        actions.append(stay)
        if not error:
            self.leave = button("仍然关闭", self.abandon)
            self.leave.add_css_class("destructive-action")
            actions.append(self.leave)
            self.update()
        area.append(actions)
        window.set_child(area)
        window.set_default_widget(stay)
        window.connect("close-request", self.cancel)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.key_pressed)
        window.add_controller(keys)
        window.present()
        stay.grab_focus()

    def key_pressed(self, _, key, *_args):
        if key == Gdk.KEY_Escape:
            return self.cancel()
        return False

    def cancel(self, *_):
        self.failed = False
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
        if self.prompt:
            prompt, self.prompt = self.prompt, None
            # The parent can close in the same turn while another caller
            # still holds a reference to the dismissed transient.
            prompt.set_transient_for(None)
            prompt.destroy()
        self.app.window.set_sensitive(True)
        return True

    def abandon(self, *_):
        if self.required:
            return
        self.active.clear()
        self.cancel()
        self.app.window.close()
