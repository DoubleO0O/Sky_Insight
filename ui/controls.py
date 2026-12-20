"""Only live view actions enter this controller. History has no action route."""
from threading import Event, Thread

from actions import ACTIONS, Confirmed, PendingAction, Refused, Target, reason
from gi.repository import Gio, GLib, Gtk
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
        choices.append(Gtk.Separator())
        self.current_nice = label("主线程优先级", "muted")
        choices.append(self.current_nice)
        row = box(spacing=6)
        self.nice = Gtk.SpinButton.new_with_range(-20, 19, 1)
        self.nice.set_numeric(True)
        self.nice.set_tooltip_text("Nice 值越小，CPU 调度优先级越高。提高优先级可能需要额外权限。")
        self.adjust = button("调整 Nice", self.adjust_nice)
        row.append(self.nice)
        row.append(self.adjust)
        choices.append(row)
        choices.append(label("数值越大，优先级越低。", "caption"))
        self.nice_for = None
        self.nice.connect("value-changed", self.nice_changed)
        self.popover.connect("show", self.show_nice)
        self.popover.set_child(choices)
        self.menu.set_popover(self.popover)

    def show_nice(self, *_):
        table = self.monitor.table
        current = (table.selection() or {}).get("nice")
        self.nice_for = (table.selected, current)
        self.nice.set_sensitive(current is not None)
        self.current_nice.set_text(f"主线程 Nice    {current}" if current is not None else "无法读取 Nice")
        self.nice.set_value(current or 0)
        self.nice_changed()

    def nice_changed(self, *_):
        self.adjust.set_sensitive(bool(self.nice_for and self.nice_for[1] is not None
                                      and self.nice.get_value_as_int() != self.nice_for[1]))

    def adjust_nice(self, *_):
        self.nice.update()
        self.popover.popdown()
        self.request("nice")

    def live_target(self):
        app, table = self.monitor, self.monitor.table
        row = table.live.get(table.selected)
        if (app.window is None or app.current_page != "tasks" or app.transferring
                or table.frozen or row is None or table.selected not in table.order
                or row["state"] in ("Z", "X", "x") or row["uid"] is None
                or not app.samples_current()):
            return None
        return Target.from_row(table.frame, row)

    def update(self):
        current = self.live_target()
        if self.pending is not None and self.pending.target != current:
            self.close()
            if self.monitor.window:
                self.monitor.notice("实时选择已变化，已取消操作。请重新核对目标。")
        self.menu.set_sensitive(current is not None and not self.working and self.pending is None)

    def request(self, action):
        app, table = self.monitor, self.monitor.table
        if self.working or not self.menu.get_sensitive() or self.pending is not None:
            return
        try:
            target = self.live_target()
            if target is None:
                raise Refused("仅可在实时列表中操作当前进程")
            protected = (app.feed.child.pid,)
            if action == "nice":
                from priority import PendingNice
                row = table.live[table.selected]
                if self.nice_for != (table.selected, row.get("nice")):
                    raise Refused("选中实例或 Nice 已经改变，请重新打开管理菜单")
                value = self.nice.get_value_as_int()
                self.pending = PendingNice(target, row["nice"], value, protected)
                text = f"调整主线程 Nice    {row['nice']} → {value}"
                confirm = "确认调整"
                hint = ("仅更改这一进程的主线程，不更改其他线程或同组进程。数值越大优先级越低。"
                        "系统可能不允许恢复到较高优先级，运行速度和响应会受到影响。")
            else:
                self.pending = PendingAction(target, action, protected)
                text, sig, hint = ACTIONS[action]
                confirm = f"{text} · {sig.name}"
        except (Refused, OSError, ValueError, IndexError, StopIteration) as exc:
            app.notice(reason(exc))
            return
        self.update()
        if self.pending is None:
            return
        info = (f"{target.name}    PID {target.pid}    UID {target.uid}\n"
                f"启动标识 {target.start} ticks    ·    仅此实例\n\n{hint}\n"
                "进程可能包含未保存的内容。确认在 30 秒后失效。")
        try:
            dialog = Gtk.AlertDialog(message=f"{text}？", detail=info)
            dialog.set_buttons(["取消", confirm])
            dialog.set_default_button(0)
            dialog.set_cancel_button(0)
            self.cancel = Gio.Cancellable()
            dialog.choose(app.window, self.cancel, self.decide, self.pending)
        except (GLib.Error, RuntimeError, MemoryError):
            self.close()
            self.update()
            app.notice("无法打开确认窗口，未执行操作。")

    def decide(self, dialog, result, pending):
        # A cancellation callback can arrive after a new dialog was opened.
        if self.pending is not pending:
            return
        self.pending = self.cancel = None
        try:
            choice = dialog.choose_finish(result)
        except GLib.Error:
            choice = 0
        # The alert can finish before a queued UI refresh cancels it.
        if choice != 1 or pending.target != self.live_target():
            pending.close()
            if choice == 1 and self.monitor.window:
                self.monitor.notice("确认时实时选择已变化，未执行操作。")
            self.update()
            return
        self.working = True
        self.update()
        action = ACTIONS[pending.action][0] if isinstance(pending, PendingAction) else "调整 Nice"
        done = self.monitor.writes.begin(
            f"PID {pending.target.pid} {action}", wait_for_result=True
        )
        gate = None

        def run():
            # A thread that started just as start() raised must not race with
            # cancellation and use the released pidfd.
            gate.wait()
            if pending.fd is not None:
                self.execute(pending, done)

        try:
            gate = Event()
            Thread(target=run, name="sky-confirm", daemon=True).start()
        except (RuntimeError, OSError, MemoryError):
            pending.close()
            self.finish("无法启动操作线程，未执行操作。请检查可用资源。", done)
        finally:
            if gate is not None:
                gate.set()

    def execute(self, pending, done):
        try:
            message = pending.confirm()
        except (Refused, OSError, ValueError, IndexError, StopIteration) as exc:
            message = reason(exc)
        except Exception:  # noqa: BLE001 - never lose a confirmed operation's completion.
            message = "无法确认进程操作结果。请刷新核对，避免重复操作。"
        finally:
            pending.close()
        GLib.idle_add(self.finish, message, done)

    def finish(self, message, done):
        self.working = False
        try:
            if self.monitor.window:
                self.monitor.notice(message)
                self.update()
                self.monitor.refresh()
        finally:
            done(None if isinstance(message, Confirmed) else message)
        return GLib.SOURCE_REMOVE

    def close(self):
        if self.pending:
            self.pending.close()
            self.pending = None
        if self.cancel:
            self.cancel.cancel()
            self.cancel = None
