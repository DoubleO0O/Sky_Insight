"""Only live view actions enter this controller. History has no action route."""
from threading import Thread

from gi.repository import Gio, GLib, Gtk

from actions import ACTIONS, PendingAction, Refused, Target, reason
from widgets import box, button, label


class ProcessControls:
    def __init__(self, monitor):
        self.monitor = monitor
        self.pending = None
        self.cancel = None
        self.working = False
        self.menu = Gtk.MenuButton(label="管理进程", tooltip_text="操作前核对目标与权限")
        self.popover = Gtk.Popover()
        choices = box(True, spacing=5, css="options")
        choices.append(label("只操作选中的进程", "muted"))
        for action, (text, sig, hint) in ACTIONS.items():
            def clicked(_, key=action):
                self.popover.popdown()
                self.request(key)
            choices.append(button(f"{text}  ·  {sig.name}", clicked, hint))
        self.popover.set_child(choices)
        self.menu.set_popover(self.popover)

    def update(self):
        app, table = self.monitor, self.monitor.table
        row = table.selection()
        eligible = (row is not None and not row.get("exited") and table.selected in table.order
                    and app.current_page == "tasks" and row["state"] not in ("Z", "X", "x") and not table.frozen and app.feed
                    and not self.working and self.pending is None)
        self.menu.set_sensitive(bool(eligible))

    def request(self, action):
        app, table = self.monitor, self.monitor.table
        if not self.menu.get_sensitive() or self.pending is not None:
            return
        try:
            row = table.selection()
            if app.current_page != "tasks" or table.frozen or row is None or table.selected not in table.live or not app.feed:
                raise Refused("仅可在实时列表中操作当前进程")
            target = Target.from_row(table.frame, row)
            self.pending = PendingAction(target, action, (app.feed.child.pid,))
        except (Refused, OSError, ValueError, IndexError, StopIteration) as exc:
            app.notice(reason(exc))
            return
        self.update()
        text, sig, hint = ACTIONS[action]
        info = (f"{target.name}    PID {target.pid}    UID {target.uid}\n"
                f"启动标识 {target.start} ticks    ·    仅此实例\n\n{hint}\n"
                "进程可能包含未保存的内容。确认在 30 秒后失效。")
        dialog = Gtk.AlertDialog(message=f"{text}？", detail=info)
        dialog.set_buttons(["取消", f"{text} · {sig.name}"])
        dialog.set_default_button(0)
        dialog.set_cancel_button(0)
        self.cancel = Gio.Cancellable()
        dialog.choose(app.window, self.cancel, self.decide)

    def decide(self, dialog, result):
        pending, self.pending = self.pending, None
        self.cancel = None
        if pending is None:
            return
        try:
            choice = dialog.choose_finish(result)
        except GLib.Error:
            choice = 0
        if choice != 1 or self.monitor.window is None:
            pending.close()
            self.update()
            return
        self.working = True
        self.update()
        Thread(target=self.execute, args=(pending,), name="sky-confirm", daemon=True).start()

    def execute(self, pending):
        try:
            message = pending.confirm()
        except (Refused, OSError, ValueError, IndexError, StopIteration) as exc:
            message = reason(exc)
        GLib.idle_add(self.finish, message)

    def finish(self, message):
        self.working = False
        if self.monitor.window:
            self.monitor.notice(message)
            self.update()
            self.monitor.refresh()
        return GLib.SOURCE_REMOVE

    def close(self):
        if self.pending:
            self.pending.close()
            self.pending = None
        if self.cancel:
            self.cancel.cancel()
