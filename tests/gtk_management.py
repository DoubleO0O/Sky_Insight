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


def approve(page, action, on_prompt=None):
    assert page.buttons[action].get_sensitive()
    subprocess.run(
        [
            "xdotool",
            "search",
            "--onlyvisible",
            "--name",
            "Sky Insight",
            "windowfocus",
            "--sync",
        ],
        timeout=3,
        check=True,
    )
    yield 120
    page.buttons[action].emit("clicked")
    yield 400
    assert page.dialog and not page.refresh.get_sensitive()
    if on_prompt:
        on_prompt()
    for key in ["Tab", "Return"]:
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", key], timeout=3, check=True
        )
        yield 150
    yield from wait(lambda: page.dialog is None and not page.busy)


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

    # Exercise the actual confirmation and independent writer against a
    # disposable pair of XDG folders, without starting any desktop entry.
    yield from approve(page, "disable")
    mask = personal.read_bytes()
    assert b"Hidden=true" in mask and entry.read_bytes() == original
    page.list.selection.set_selected(0)
    yield from wait(lambda: page.current and page.current["restore"])
    assert "系统" in page.detail.get_text()
    replacement = original.replace(b"/usr/bin/true", b"/usr/bin/false")
    yield from approve(page, "restore", lambda: entry.write_bytes(replacement))
    assert personal.read_bytes() == mask and entry.read_bytes() == replacement
    assert "刷新" in page.message.get_text() and page.current is None
    assert not page.tools.get_visible()
    print("PASS stale system command behind an unchanged title blocks restore")
    page.reload()
    yield from wait(lambda: page.reader.cancel is None and page.items)
    page.list.selection.set_selected(0)
    yield from wait(lambda: page.current and page.current["restore"])
    yield from approve(page, "restore")
    assert not personal.exists() and entry.read_bytes() == replacement
    assert page.items[0]["enabled"] and "操作后读到" in page.message.get_text()
    print("PASS refreshed confirmation restores the current system entry")
    irregular = entry.with_name("bad\u202e.desktop")
    irregular.write_bytes(original)
    page.reload()
    yield from wait(lambda: page.reader.cancel is None and len(page.items) == 2)
    bad = next(i for i, row in enumerate(page.items) if row["protected"])
    page.list.selection.set_selected(bad)
    yield from wait(lambda: page.current and page.current["protected"])
    assert "只读" in page.detail.get_text() and "\u202e" not in page.title.get_text()
    assert not page.tools.get_visible() and irregular.read_bytes() == original
    page.list.selection.set_selected(1 - bad)
    yield from wait(lambda: page.current and page.current["name"] == entry.name)
    assert page.buttons["disable"].get_sensitive()
    print("PASS unsafe display name is read-only and cannot shadow a normal entry")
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
    private = Path(temp) / "user"
    shared = Path(temp) / "system"
    os.environ.update(
        XDG_CONFIG_HOME=str(private),
        XDG_CONFIG_DIRS=str(shared),
        DBUS_SESSION_BUS_ADDRESS="disabled:",
    )
    entry = shared / "autostart" / "example.desktop"
    personal = private / "autostart" / entry.name
    entry.parent.mkdir(parents=True)
    original = b"[Desktop Entry]\nType=Application\nName=Example\nExec=/usr/bin/true\n"
    entry.write_bytes(original)
    scenario = steps()
    GLib.timeout_add(80, advance)
    code = app.run(["management-test"])
if errors:
    raise AssertionError(errors)
assert not code and app.feed is None
