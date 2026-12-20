"""Visible consent and session controls for in-memory background sampling."""

import time
from pathlib import Path
from threading import Thread

from gi.repository import Gio, GLib
from login import SERVICE, Login, LoginError

APP = "io.github.DoubleO0O.SkyInsight"
PATH = "/" + APP.replace(".", "/")
ACTION = "stop-background"
STATUS = {
    "foreground": "仅在窗口打开时记录",
    "armed": "已允许本次关窗后记录",
    "background": "后台记录中",
    "delayed": "后台采样已过期，重新打开窗口可恢复",
}


def describe(bus, action, *, stop):
    """Name ownership and the action export briefly diverge across exec."""
    deadline = time.monotonic() + 1.4
    delay = 0.025
    owner = None

    def remaining():
        return max(1, int((deadline - time.monotonic()) * 1000))

    while True:
        try:
            current, = bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                "GetNameOwner", GLib.Variant("(s)", (APP,)), GLib.VariantType.new("(s)"),
                Gio.DBusCallFlags.NO_AUTO_START, remaining(), None).unpack()
            if stop and owner is not None and owner != current:
                raise ValueError("session changed")
            owner = current
            (_, _, states), = bus.call_sync(
                owner, PATH, "org.gtk.Actions", "Describe", GLib.Variant("(s)", (action,)),
                GLib.VariantType.new("((bgav))"), Gio.DBusCallFlags.NO_AUTO_START,
                remaining(), None).unpack()
            return owner, states
        except GLib.Error as error:
            missing = any(error.matches(Gio.dbus_error_quark(), kind)
                          for kind in (Gio.DBusError.SERVICE_UNKNOWN, Gio.DBusError.NAME_HAS_NO_OWNER))
            registering = any(error.matches(Gio.dbus_error_quark(), kind) for kind in (
                Gio.DBusError.INVALID_ARGS, Gio.DBusError.UNKNOWN_METHOD,
                Gio.DBusError.UNKNOWN_OBJECT, Gio.DBusError.UNKNOWN_INTERFACE,
                Gio.DBusError.NO_REPLY))
            if not missing and not registering:
                raise
            if missing and owner is not None and stop:
                raise ValueError("session ended") from error
            # A missing application is normal. Limit that case to a short
            # handover window without activating a new recorder.
            if remaining() <= delay * 1000 or (missing and owner is None and delay >= 0.2):
                if missing:
                    return None, []
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def remote(stop=False, *, sampling=False):
    """Never replay a stop request or redirect it to a replacement owner."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        from health import ACTION as stats
        owner, states = describe(bus, stats if sampling else ACTION, stop=stop)
        if not owner:
            print("当前没有运行中的天空洞察")
            return 1 if sampling else 0
        if sampling:
            import json

            from health import validate
            if not states or not validate(states[0]):
                print("尚无有效采样状态")
                return 1
            print(json.dumps(states[0], sort_keys=True, separators=(",", ":")))
            return 0
        state, count = states[0]
        if state not in STATUS or type(count) is not int or not 0 <= count <= 14401:
            raise ValueError("invalid recorder state")
        if stop and state in ("armed", "background", "delayed"):
            bus.call_sync(owner, PATH, "org.gtk.Actions", "Activate",
                          GLib.Variant("(sava{sv})", (ACTION, [], {})), GLib.VariantType.new("()"),
                          Gio.DBusCallFlags.NO_AUTO_START, 2000, None)
            print("已请求停止本次后台记录。登录设置保持不变。")
        else:
            print(f"{STATUS[state]} · {count} 个采样点")
        return 0
    except (GLib.Error, KeyError, ValueError, IndexError, TypeError):
        pass
    print("无法核对会话中的天空洞察，请从应用菜单打开。")
    return 1


class Background:
    def __init__(self, record):
        from health import SamplingStatus
        from widgets import box, button, label

        self.record, self.app = record, record.app
        self.sampling = SamplingStatus(self.app)
        self.login = Login()
        self.at_login = False
        self.session = self.app.get_dbus_connection() is not None
        self.action = Gio.SimpleAction.new_stateful(ACTION, None, GLib.Variant("(su)", ("foreground", 0)))
        self.action.connect("activate", lambda *_: self.stop())
        self.action.connect("change-state", lambda *_: None)
        self.app.add_action(self.action)
        area = record.section("后台与登录")
        row = box()
        self.toggle = button("本次允许后台记录", self.toggle_session)
        self.toggle.set_sensitive(self.session)
        self.startup = button("登录时记录", self.toggle_login)
        self.startup.set_sensitive(False)
        row.append(self.toggle)
        row.append(self.startup)
        row.append(button("完全退出", lambda _: self.app.quit_completely()))
        area.append(row)
        self.status = label("", "muted", wrap=True)
        area.append(self.status)
        self.info = label("正在检查登录设置…", "caption", wrap=True)
        area.append(self.info)
        area.append(label("后台仅保留内存历史，停止长期写入和硬件探测。重新打开可回看。"
                          "Ctrl+Q 完全退出并清空临时记录。", "caption", wrap=True))
        self.update()
        self.configure_login()

    def update(self):
        state = "armed" if self.app.keep else "foreground"
        self.status.set_text(STATUS[state] if self.session else "缺少会话总线，仅支持前台采样")
        self.toggle.set_label("停止本次后台记录" if self.app.keep else "本次允许后台记录")
        self.progress()
        self.app.background_indicator.set_visible(self.app.keep)

    def progress(self):
        count = len(self.app.timeline.points)
        state = "armed" if self.app.keep else "foreground"
        self.action.set_state(GLib.Variant("(su)", (state, count)))

    def toggle_session(self, *_):
        if self.app.keep:
            self.stop()
        elif self.session:
            self.record.ask("本次关闭窗口后继续记录？",
                            "仅在内存保留近期的资源、进程名称和实例标识。关窗后停止长期写入和硬件探测。"
                            "从应用菜单重新打开，按 Ctrl+Q 可完全退出。不会自动开启下次登录记录。",
                            "允许后台记录", self.enable)

    def enable(self):
        if self.session and not self.record.closed:
            self.app.keep = True
            self.update()

    def stop(self):
        if self.record.closed:
            return
        self.app.keep = False
        self.update()

    def configure_login(self, requested=None):
        self.startup.set_sensitive(False)
        finish = self.app.writes.begin("登录设置") if requested is not None else None

        def work():
            error = None
            try:
                installed = (Path("/usr/lib/systemd/user") / SERVICE).is_file()
                if requested is not None:
                    self.login.change(requested)
                active = self.login.active()
                message = ("已允许在图形会话登录时开始内存记录。" if active else "登录后不自动记录。")
                if not installed:
                    message += " 当前环境未安装登录服务。"
                else:
                    message += " 需要桌面启动 systemd 图形会话目标。"
                available = active or (installed and self.session)
            except (LoginError, OSError) as exc:
                message = str(exc) if isinstance(exc, LoginError) else "无法读写登录设置，请检查配置目录。"
                message += " 尚未确认登录时是否记录，请重新核对。"
                error = message
                active, available = None, True
            GLib.idle_add(self.login_ready, active, available, message, finish, error)

        try:
            Thread(target=work, name="sky-login", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            error = "无法启动登录设置任务，请稍后再试。"
            self.login_ready(None, True, error, finish, error)

    def login_ready(self, active, available, message, finish, error):
        if finish:
            finish(error)
        if not self.record.closed:
            self.at_login = active
            self.info.set_text(message)
            if active is None:
                self.startup.set_label("重新核对登录设置")
            else:
                self.startup.set_label("取消登录记录" if active else "登录时记录")
            self.startup.set_sensitive(available)

    def toggle_login(self, *_):
        if self.at_login is None:
            self.configure_login()
        elif self.at_login:
            self.configure_login(False)
        else:
            self.record.ask("允许登录后自动记录？",
                            "仅在当前用户的图形会话中生效。每次登录后在内存保留最近 15 分钟的资源读数、"
                            "进程名称和实例标识。不会自动写入长期记录。可随时在此取消。",
                            "允许登录记录", lambda: self.configure_login(True))
