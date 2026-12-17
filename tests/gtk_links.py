"""Exercise optional session navigation on an isolated GTK display with test peers."""

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from unittest.mock import patch

if os.environ.get("SKY_TEST_SESSION") != "isolated":
    raise SystemExit("Use a private display and session bus")
if "--installed" in sys.argv:
    if os.environ.get("WLR_BACKENDS") != "headless" or not os.environ.get("WAYLAND_DISPLAY"):
        raise SystemExit("Use an isolated headless Wayland session")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif not os.environ.get("DISPLAY") or os.environ.get("SKY_INSIGHT_TEST_DISPLAY") != os.environ["DISPLAY"]:
    raise SystemExit("Use an isolated X11 display")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))

from dbus_partners import fixture
from main import GLib, Monitor

app = Monitor()
errors = []


def until(predicate):
    limit = time.monotonic() + 6
    while not predicate():
        assert time.monotonic() < limit, app.links.status.get_text()
        yield 60


def steps():
    yield from until(lambda: app.window and app.table.latest and app.window.get_mapped())
    panel = app.links
    assert panel.reader.cancel is None and panel.data is None
    if "--installed" in sys.argv:
        # A Wayland surface can be mapped before keyboard focus is granted.
        yield from until(lambda: app.window.is_active())
        writer = subprocess.Popen(
            [
                "wtype",
                "-s",
                "120",
                "-M",
                "ctrl",
                "-s",
                "80",
                "-k",
                "8",
                "-s",
                "80",
                "-m",
                "ctrl",
                "-s",
                "150",
            ]
        )
        yield from until(lambda: writer.poll() is not None and app.current_page == "links")
        assert writer.returncode == 0
    else:
        app.open_page("links")
    yield from until(lambda: panel.reader.cancel is None)
    assert not panel.open.get_sensitive() and not panel.list.items
    print("PASS absent provider", panel.status.get_text())
    before = app.table.latest["sequence"]
    for index in (1, 2, 3):
        panel.picker.set_selected(index)
        yield from until(lambda: panel.reader.cancel is None)
        assert not panel.open.get_sensitive() and not panel.list.items
    yield from until(lambda: app.table.latest["sequence"] > before)
    print("PASS independent monitoring during failed queries")
    sample = {
        "package": "sky-gallery-editor",
        "title": "轻编辑",
        "version": "0.1.0-25",
        "selected": False,
        "status": "已安装停用",
    }
    from partners import clock_ms

    result = {"core": sample["version"], "items": [sample], "at_ms": clock_ms(), "navigate": False}
    with patch("gallery_catalogue.snapshot", return_value=result) as read:
        panel.picker.set_selected(2)
        yield from until(lambda: panel.reader.cancel is None)
        assert not read.called and panel.components.get_visible()
        panel.components.emit("clicked")
        yield from until(lambda: panel.reader.cancel is None)
        assert read.call_count == 1 and "已安装 1 / 1" in panel.status.get_text()
        panel.list.selection.set_selected(0)
        assert "已安装停用" in panel.title.get_text() and "个人设置未选用" in panel.details.get_text()
        assert not panel.open.get_visible() and not panel.open.get_sensitive() and not panel.members
        assert panel.components.get_label() == "返回任务列表"
        panel.reload()
        yield from until(lambda: panel.reader.cancel is None)
        assert read.call_count == 2
        panel.data["at_ms"] -= 60_000
        yield from until(lambda: panel.data is None)
        assert not panel.list.items and "过期" in panel.status.get_text()
        panel.components.emit("clicked")
        yield from until(lambda: panel.reader.cancel is None)
        assert not panel.catalogue and read.call_count == 2
        panel.components.emit("clicked")
        panel.picker.set_selected(3)
        yield from until(lambda: panel.reader.cancel is None)
        assert not panel.catalogue and not panel.components.get_visible() and not panel.data
    print("PASS explicit Gallery catalogue, refresh, expiry and cancelled result on a fixture")
    if "--installed" in sys.argv:
        with fixture(expected=["LocateWindow win-2"]):
            panel.picker.set_selected(0)
            yield from until(lambda: panel.reader.cancel is None and panel.shared)
            assert len(panel.members) == 1 and len(panel.list.items) == 2
            assert not panel.open.get_sensitive()
            panel.list.selection.set_selected(1)
            assert "共享" in panel.details.get_text()
            assert "隐藏" in panel.title.get_text() and panel.open.get_sensitive()
            yield 180
            subprocess.run(["grim", "fixture-shared-windows.png"], check=True, timeout=4)
            panel.open.emit("clicked")
            panel.navigate()
            yield from until(lambda: not panel.sending)
            assert "已确认" in panel.status.get_text() and not panel.data
        print("PASS shared process, hidden window and explicit single navigation on a fixture")
        with fixture(kind="modules", expected=["ShowModule raster"]):
            panel.picker.set_selected(3)
            yield from until(lambda: panel.reader.cancel is None)
            panel.list.selection.set_selected(0)
            assert "系统软件包" in panel.title.get_text()
            panel.open.emit("clicked")
            yield from until(lambda: not panel.sending)
            assert "已确认" in panel.status.get_text()
        with fixture(kind="gallery"):
            panel.picker.set_selected(2)
            yield from until(lambda: panel.reader.cancel is None)
            panel.list.selection.set_selected(0)
            assert "3 / 4" in panel.title.get_text()
            assert not panel.open.get_visible() and not panel.open.get_sensitive()
            panel.data["at_ms"] -= 60_000
            yield from until(lambda: not panel.data)
            assert not panel.list.items and "过期" in panel.status.get_text()
        print("PASS module navigation, task progress and expiry on fixtures")
        with fixture(mode="slow"):
            panel.picker.set_selected(0)
            yield 130
            app.open_page("overview")
            yield 1300
            assert not panel.reader.cancel and not panel.list.items and panel.data is None
        print("PASS page change cancels stale lookup")
    app.open_page("tasks")
    assert app.samples_current() and app.table.rows
    app.window.close()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate all GTK callback failures to the test runner.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return GLib.SOURCE_REMOVE


scenario = steps()
GLib.timeout_add(80, advance)
status = app.run(["test-desktop-links"])
if errors:
    raise AssertionError(errors)
assert status == 0 and app.feed is None
