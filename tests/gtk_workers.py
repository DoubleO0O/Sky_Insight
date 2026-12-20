"""A process list must remain usable if optional workers cannot start."""

import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from unittest.mock import patch

if "--installed" in sys.argv:
    if os.environ.get("WLR_BACKENDS") != "headless" or os.environ.get("SKY_TEST_SESSION") != "isolated":
        raise SystemExit("Use an isolated headless desktop")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use a dedicated display")

from archive import Policy
from jobs import Reader
from main import GLib, Monitor
from probe import Probe

blocked = {
    "sky-settings", "sky-screens-load", "sky-archive", "sky-archive-read",
    "sky-hardware", "sky-lookup", "sky-login",
}
denials = []
probes = []
errors = []
start = threading.Thread.start


def limited(thread):
    if thread.name in blocked:
        denials.append(thread.name)
        raise RuntimeError("test worker limit")
    start(thread)


def observe(probe, mode):
    probes.append(mode)
    return {"mode": mode, "time": time.clock_gettime(time.CLOCK_BOOTTIME), "gpu_state": "已关闭"}


def wait(condition, description):
    for _ in range(160):
        if condition():
            return
        yield 50
    raise AssertionError(description)


def steps():
    yield from wait(lambda: app.window and app.table.frame, "no initial live process list")
    assert app.watch_source and app.feed and app.feed.child.poll() is None
    engine = app.feed.child
    settings = app.display_settings
    assert settings.ready and not settings.save.get_sensitive() and "保留" in settings.message.get_text()
    app.focus_search()
    app.search.set_text(f"pid:{engine.pid}")
    yield from wait(lambda: len(app.table.rows) == 1 and app.table.rows[0]["pid"] == engine.pid, "search")
    frame = app.table.frame["sequence"]
    yield from wait(lambda: app.table.frame["sequence"] > frame, "live sampling stopped")
    print("PASS optional settings and hardware failures keep the original sampler searchable", flush=True)

    app.open_page("dashboard")
    board = app.dashboard
    assert not board.busy and board.widget.get_sensitive() and board.board.tiles
    assert not board.save_button.get_sensitive() and "默认布局" in board.message.get_text()
    app.open_page("record")
    record = app.record
    record.root = root
    assert record.background.at_login is None and record.background.startup.get_sensitive()
    assert "重新核对" in record.background.startup.get_label()
    record.read()
    assert not record.loading and "无法启动" in record.result.get_text() and record.open.get_sensitive()
    record.record(Policy())
    assert record.recorder.failure and not record.recorder.active
    assert "无法启动" in record.status.get_text() and record.start.get_sensitive()
    assert not record.stop.get_sensitive() and not record.pause.get_sensitive()
    assert not (root / "sky-insight-history").exists()
    print("PASS unread layouts and failed archive startup leave storage untouched", flush=True)

    app.open_page("management")
    panel = app.management
    yield from wait(lambda: "未能启动" in panel.message.get_text(), "management left loading")
    assert panel.reader.cancel is None and panel.refresh.get_sensitive() and not panel.current
    reader, replies = Reader("details.py"), []
    reader.read_task(lambda _: {"unused": True}, replies.append)
    reader.stop()
    reader.read_task(lambda _: {"unused": True}, replies.append)
    assert set(denials) == blocked and not probes
    blocked.clear()
    reader.read_task(lambda _: {"current": True}, replies.append)
    yield from wait(lambda: replies, "replacement did not finish")
    assert replies == [{"current": True}] and reader.cancel is None
    replies.clear()

    def failing_read(_):
        raise OSError("simulated local read failure")

    reader.read_task(failing_read, replies.append)
    yield from wait(lambda: replies, "failed lookup was left pending")
    assert len(replies) == 1 and "error" in replies[0] and reader.cancel is None
    print("PASS failed lookup remains cancellable and cannot replace a newer reply", flush=True)

    app.open_page("devices")
    assert "F5" in app.devices.freshness.get_text()
    app.devices.mode.set_selected(3)
    assert app.probe.mode == "off" and not probes
    app.refresh()
    yield from wait(lambda: "error" not in app.probe.snapshot(), "hardware retry failed")
    assert probes == ["off"] and app.feed.child is engine and engine.poll() is None
    assert display.read_bytes() == screens.read_bytes() == original
    print("PASS explicit retry preserves disabled GPU monitoring and the live sampler", flush=True)

    app.open_page("record")
    record.record(Policy(period=1))
    yield from wait(lambda: record.recorder.written > 0, "writer did not recover")
    record.end()
    yield from wait(lambda: not record.recorder.thread.is_alive(), "writer did not close")
    assert not record.recorder.failure
    record.read()
    yield from wait(lambda: not record.loading, "reader did not recover")
    assert record.page and len(record.page.points) == record.recorder.written
    print("PASS explicit archive retry records and reads back live samples", flush=True)
    app.quit_completely()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    return GLib.SOURCE_REMOVE


def failed(kind, error, trace):
    # Include GTK signal handlers, whose exceptions do not escape app.run().
    errors.append("".join(traceback.format_exception(kind, error, trace)))
    app.quit()


with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    os.environ["XDG_CONFIG_HOME"] = str(root)
    folder = root / "sky-insight"
    folder.mkdir(mode=0o700)
    display = folder / "display.json"
    screens = folder / "screens.json"
    original = b'{"unread":true}'
    for path in (display, screens):
        path.write_bytes(original)
    app = Monitor()
    scenario = steps()
    with (
        patch.object(threading.Thread, "start", limited),
        patch.object(Probe, "_run", observe),
        patch.object(sys, "excepthook", failed),
    ):
        GLib.timeout_add(80, advance)
        code = app.run(["sky-optional-worker-test"])
    assert not errors, errors
    assert code == 0 and app.feed is None and app.window is None and not blocked
