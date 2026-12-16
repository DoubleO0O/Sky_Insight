"""Exercise status queries during GApplication registration on a private bus."""

import contextlib
import io
import os
import subprocess
import sys
import time
from pathlib import Path

if os.environ.get("SKY_TEST_SESSION") != "isolated" or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
    raise SystemExit("Run under a dedicated dbus-run-session")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from background import ACTION, APP, PATH, remote
from gi.repository import Gio, GLib


def fixture():
    app = Gio.Application(application_id=APP)
    if not app.register(None) or app.get_is_remote():
        raise SystemExit("Private bus already in use")

    def install():
        state = GLib.Variant("(su)", ("background", 37))
        action = Gio.SimpleAction.new_stateful(ACTION, None, state)
        action.connect("activate", lambda *_: print("activated", flush=True))
        app.add_action(action)
        return GLib.SOURCE_REMOVE

    def activate(app):
        app.hold()
        if "--departing" in sys.argv:
            GLib.timeout_add(140, lambda: app.quit() or GLib.SOURCE_REMOVE)
        elif "--missing" not in sys.argv:
            GLib.timeout_add(250, install)
        GLib.timeout_add(5000, lambda: app.quit() or GLib.SOURCE_REMOVE)
        print("registered", flush=True)

    app.connect("activate", activate)
    raise SystemExit(app.run(["registration-fixture"]))


if "--fixture" in sys.argv:
    fixture()

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
assert bus.get_unique_name() == ":1.0", "Use a fresh session bus"


def query(**options):
    stream = io.StringIO()
    start = time.monotonic()
    with contextlib.redirect_stdout(stream):
        status = remote(**options)
    duration = time.monotonic() - start
    print("query", options, status, stream.getvalue().strip(), round(duration, 3), flush=True)
    assert duration < 2.5
    return status, stream.getvalue()


for extra in ([], ["--missing"], ["--departing"]):
    with subprocess.Popen([sys.executable, "-Bu", __file__, "--fixture", *extra],
                          stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout.readline().strip() == "registered"
            try:
                bus.call_sync(APP, PATH, "org.gtk.Actions", "Describe", GLib.Variant("(s)", (ACTION,)),
                              None, Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            except GLib.Error as exc:
                print("Before export", Gio.DBusError.get_remote_error(exc), flush=True)
            else:
                raise AssertionError("Fixture exported the action too soon")
            status, message = query(stop="--departing" in extra)
            if extra:
                assert status == 1
            else:
                assert status == 0 and "后台记录中 · 37 个采样点" in message
                assert query(stop=True)[0] == 0
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=3)
        assert proc.stdout.read().splitlines() == ([] if extra else ["activated"])
assert "没有运行" in query()[1]
assert query(sampling=True)[0] == 1
print("PASS delayed action, single activation, missing action and absent owner")
