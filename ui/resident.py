"""The opt-in memory recorder runs without importing GTK or probing GPUs."""

import os
import sys
from pathlib import Path
from threading import Thread

if __name__ == "__main__":
    from session_user import require_session_user

    require_session_user()

from background import ACTION, APP
from feed import Feed, fresh
from gi.repository import Gio, GLib
from health import SamplingStatus
from history import Timeline
from login import Login, LoginError
from memory_session import MemorySession, SessionError, receive, switch


class Resident(Gio.Application):
    def __init__(self, session):
        super().__init__(application_id=APP, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.session = session
        self.sampling = SamplingStatus(self)
        self.feed = None
        self.watch = None
        self.opening = False
        self.transfer = None
        self.notified = False
        self.closing = False
        self.last_sample = None
        self.sampling_timer = None
        stop = Gio.SimpleAction.new_stateful(ACTION, None, GLib.Variant("(su)", ("background", len(session.line.points))))
        self.status = stop
        stop.connect("activate", lambda *_: self.stop())
        stop.connect("change-state", lambda *_: None)
        self.add_action(stop)
        show = Gio.SimpleAction.new("show", None)
        show.connect("activate", lambda *_: self.activate())
        self.add_action(show)

    def do_activate(self):
        if self.closing or self.opening:
            return
        # A held session can outlive its sampler. Activation must still reopen
        # the existing history instead of starting a second background session.
        if self.watch is not None:
            self.opening = True
            try:
                Thread(target=self.export, name="sky-reopen", daemon=True).start()
            except (RuntimeError, OSError, MemoryError):
                self.ready(None)
            return
        bus = self.get_dbus_connection()
        if not bus:
            self.quit()
            return
        self.hold()
        self.watch = Gio.bus_watch_name_on_connection(
            bus, "org.freedesktop.Notifications", Gio.BusNameWatcherFlags.NONE,
            self.notify_user, None)
        bus.connect("closed", lambda *_: self.stop())
        try:
            self.feed = Feed(self.sample)
            self.feed.send(f"interval {self.session.line.expected_ms}")
            self.last_sample = self.feed.started_ms
            self.sampling_timer = GLib.timeout_add(1000, self.watch_feed)
        except (OSError, RuntimeError, MemoryError):
            self.feed_failed()
            if self.closing:
                return
        if Path(__file__).resolve().parent == Path("/usr/lib/sky-insight"):
            GLib.timeout_add_seconds(5, self.check_install)

    def check_install(self):
        if not Path("/usr/bin/sky-insight").is_file() or not Path(__file__).is_file():
            self.stop()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def notify_user(self, *_, retry=False):
        if not self.closing:
            if retry:
                note = Gio.Notification.new("暂时无法打开历史")
                note.set_body("请检查可用内存后重试，或停止本次记录。")
            elif self.feed is None:
                note = Gio.Notification.new("天空洞察后台采样已中断")
                note.set_body("已保留内存历史。重新打开可回看并恢复采样，或停止本次记录。")
            else:
                note = Gio.Notification.new("天空洞察正在后台记录")
                note.set_body("仅保留内存历史。点击重新打开，或停止本次记录。")
            note.set_default_action("app.show")
            note.add_button("停止本次后台记录", "app.stop-background")
            self.send_notification("background", note)
            self.notified = True

    def mark_delayed(self):
        line = self.session.line
        self.sampling.invalidate()
        line.next_gap = "后台采样中断"
        self.status.set_state(GLib.Variant("(su)", ("delayed", len(line.points))))

    def watch_feed(self):
        if not self.opening and not self.closing and not fresh(self.last_sample, self.session.line.expected_ms):
            self.mark_delayed()
        return GLib.SOURCE_CONTINUE

    def feed_failed(self):
        if not self.session.line.points and not self.opening:
            self.stop()
            return
        self.mark_delayed()
        self.close_feed()
        if self.notified:
            self.notify_user()

    def sample(self, frame):
        if self.closing or self.feed is None:
            return
        if "error" in frame:
            self.feed_failed()
        elif not self.opening:
            self.last_sample = frame["elapsed_ms"]
            if not fresh(self.last_sample, self.session.line.expected_ms):
                self.watch_feed()
                return
            frame["hardware"] = {"gpu_state": "后台未探测"}
            self.session.line.append(frame, self.session.pins)
            self.sampling.update(frame, self.session.line, self.feed)
            self.status.set_state(GLib.Variant("(su)", ("background", len(self.session.line.points))))

    def export(self):
        try:
            fd = self.session.seal()
        except (ValueError, TypeError, OverflowError, OSError, SessionError, MemoryError):
            fd = None
        GLib.idle_add(self.ready, fd)

    def ready(self, fd):
        if self.closing:
            if fd is not None:
                os.close(fd)
        elif fd is not None:
            self.transfer = fd
            self.stop()
        else:
            self.opening = False
            if self.feed is None and not self.session.line.points:
                self.stop()
            elif self.notified:
                self.notify_user(retry=True)
        return GLib.SOURCE_REMOVE

    def close_feed(self):
        if self.sampling_timer:
            GLib.source_remove(self.sampling_timer)
            self.sampling_timer = None
        if self.feed:
            self.feed.close()
            self.feed = None

    def stop(self):
        if self.closing:
            return
        self.closing = True
        if self.notified:
            self.withdraw_notification("background")
        if self.watch is not None:
            Gio.bus_unwatch_name(self.watch)
            self.watch = None
        self.close_feed()
        self.quit()


def main(login=False):
    try:
        if login:
            if not Login().active():
                return 0
            session = MemorySession(Timeline(), set(), "balanced")
        else:
            session = receive()
            if session is None:
                return 2
        app = Resident(session)
        if not app.register(None) or app.get_is_remote():
            return 0
        result = app.run([sys.argv[0]])
        if app.transfer is not None:
            switch(app.transfer, background=False)
        return result
    except (OSError, GLib.Error, SessionError, LoginError) as exc:
        print(f"后台记录无法启动，{type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
