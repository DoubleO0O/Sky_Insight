"""Verify denial and cancellation on a private test display with test configuration."""

import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

if not os.environ.get("DISPLAY") or os.environ["DISPLAY"] != os.environ.get(
    "SKY_INSIGHT_TEST_DISPLAY"
):
    raise SystemExit("A dedicated SKY_INSIGHT_TEST_DISPLAY is required")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from main import GLib, Monitor

app = Monitor()
errors = []


def wait(predicate):
    for _ in range(180):
        if predicate():
            return
        yield 45
    raise AssertionError(app.management.message.get_text())


def steps():
    yield from wait(lambda: app.window and app.table.frame)
    frame = app.table.frame
    app.open_page("management")
    page = app.management
    yield from wait(lambda: page.reader.cancel is None)
    assert not page.items and not page.tools.get_visible()
    print("PASS session unavailable", page.message.get_text())
    page.picker.set_selected(2)
    yield from wait(lambda: page.reader.cancel is None)
    assert len(page.items) == 1, page.message.get_text()
    page.list.selection.set_selected(0)
    yield 350
    assert page.current["enabled"] and page.buttons["disable"].get_visible()
    if dest := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
        from PIL import ImageGrab

        ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(Path(dest) / "entries.png")
    page.buttons["disable"].emit("clicked")
    yield 450
    assert page.dialog is not None
    subprocess.run(
        [
            "xdotool",
            "search",
            "--onlyvisible",
            "--class",
            ".*",
            "windowfocus",
            "key",
            "Escape",
        ],
        timeout=3,
        check=True,
    )
    if page.dialog:
        page.dialog.cancel()
    yield from wait(lambda: page.dialog is None)
    assert entry.read_bytes() == original and not page.busy
    assert not app.controls.menu.get_sensitive()
    yield from wait(lambda: app.table.frame["sequence"] > frame["sequence"])
    print("PASS cancellation unchanged, live monitoring remains available")
    app.window.close()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate every failure from GTK callbacks to the test runner.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return False


with tempfile.TemporaryDirectory() as temp:
    os.environ.update(
        XDG_CONFIG_HOME=temp, XDG_CONFIG_DIRS=temp, DBUS_SESSION_BUS_ADDRESS="disabled:"
    )
    entry = Path(temp) / "autostart" / "example.desktop"
    entry.parent.mkdir()
    original = b"[Desktop Entry]\nType=Application\nName=Example\nExec=/usr/bin/true\n"
    entry.write_bytes(original)
    scenario = steps()
    GLib.timeout_add(80, advance)
    code = app.run(["management-test"])
if errors:
    raise AssertionError(errors)
assert not code and app.feed is None
