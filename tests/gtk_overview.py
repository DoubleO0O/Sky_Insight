"""Overview navigation with an existing search, a locked row and live samples."""

import os
import subprocess
import sys
import traceback
from pathlib import Path

if "--installed" in sys.argv:
    if (
        os.environ.get("SKY_TEST_SESSION") != "isolated"
        or os.environ.get("WLR_BACKENDS") != "headless"
        or not Path("/dev/virtio-ports/sky.results").is_char_device()
    ):
        raise SystemExit("Use a disposable Wayland guest")
    directory = Path("/usr/lib/sky-insight")
elif (
    os.getpid() == 1
    and os.environ.get("DISPLAY")
    and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]
):
    directory = Path(__file__).resolve().parents[1] / "ui"
else:
    raise SystemExit("Use an isolated display and private PID namespace")
sys.path.insert(0, str(directory))

from main import GLib, Gtk, Monitor

app = Monitor()
errors = []


def wait(check, what):
    for _ in range(200):
        if check():
            return
        yield 40
    raise AssertionError(what)


def steps():
    yield from wait(lambda: app.window and len(app.timeline.points) >= 2, "first measurements")
    app.focus_search()
    app.search.set_text(f"pid:{os.getpid()}")
    app.pick_first()
    app.toggle_lock(None)
    item = app.table.selected
    assert item and item[1] == os.getpid() and item == app.table.locked
    app.open_page("overview")
    app.overview.open_processes("rss")
    yield 160
    assert app.current_page == "tasks"
    assert not app.search.get_text() and not app.table.query, (
        "查看全部 still filters by the old query"
    )
    assert len(app.table.rows) > 1 and app.table.sort == "rss"
    assert app.table.selected == app.table.locked == item
    print("PASS show all clears the previous search and retains the locked instance")
    app.search.set_text(f"pid:{os.getpid()}")
    app.pick_first()
    app.hold_sort.set_active(True)
    app.freeze.set_active(True)
    frozen = app.table.frame
    app.open_page("overview")
    yield from wait(lambda: app.table.latest is not frozen, "overview did not receive live data")
    app.overview.open_processes("cpu")
    yield 180
    assert app.table.frame is frozen and app.table.frozen and app.table.hold_order
    assert app.table.sort == "rss" and not app.search.get_text() and not app.table.query
    assert app.table.selected == app.table.locked == item
    print("PASS show all keeps both pause controls and previous order")
    app.hold_sort.set_active(False)
    app.freeze.set_active(False)
    app.process_view.set_selected(2)
    app.search.set_text("pid:0")
    app.open_page("overview")
    app.overview.open_processes("cpu")
    yield 120
    assert app.table.view == "tasks" and app.table.sort == "cpu"
    assert not app.table.query and len(app.table.rows) > 1
    print("PASS normal show all selects flat process view and requested ranking")

    app.open_page("overview")
    app.format_checks["normalized"].set_active(True)
    assert "整机 100%" in app.overview.explanation.get_text()
    row = next(r for r in app.overview.rows["rss"] if r.key == item)
    assert row.button.get_sensitive()
    if "--installed" in sys.argv:
        key_command = ["wtype", "-s", "180", "-k", "Return", "-s", "100"]
    else:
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
            check=True,
            timeout=4,
        )
        key_command = ["xdotool", "key", "--clearmodifiers", "Return"]
    app.window.set_focus_visible(True)
    row.button.grab_focus()
    yield from wait(lambda: row.interacting(), "keyboard focus")
    before = app.table.latest
    yield from wait(lambda: before is not app.table.latest, "sampling during keyboard focus")
    assert app.overview.order_notes["rss"].get_visible() and row.key == item
    assert app.controls.live_target() is None
    key = subprocess.Popen(key_command)
    yield from wait(lambda: key.poll() is not None, "keyboard input")
    assert not key.returncode
    yield from wait(lambda: app.inspector and app.inspector.data, "live inspector did not load")
    assert app.inspector.key == item and app.inspector.task["pid"] == os.getpid()
    assert app.current_page == "overview"
    app.inspector.window.close()
    app.nav_buttons["overview"].grab_focus()
    assert not app.inspector
    print("PASS live process details open from the overview without changing the table")

    # Keep a press active for a frame and replace exactly one birth time.
    # No signals or file actions are requested for the substituted row.
    current = app.table.latest
    row.button.set_state_flags(Gtk.StateFlags.ACTIVE, False)
    try:
        assert row.interacting()
        changed = [
            dict(p, start=p["start"] + 1) if p["pid"] == item[1] else p
            for p in current["processes"]
        ]
        app.table.latest = dict(current, processes=changed)
        app.overview.show()
        assert row.key == item and not row.button.get_sensitive()
        assert "已退出" in row.value.get_text()
        row.button.emit("clicked")
        assert not app.inspector
    finally:
        app.table.latest = current
        row.button.unset_state_flags(Gtk.StateFlags.ACTIVE)
    app.overview.show()
    assert row.key == item and row.button.get_sensitive()
    assert app.table.selected == app.table.locked == item
    print("PASS replacement during a press cannot redirect the inspector")
    app.error("test interruption")
    assert not row.button.get_sensitive()
    row.button.emit("clicked")
    assert not app.inspector
    print("PASS stale sample cannot open a new inspector")
    app.quit_completely()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate failures across the GTK callback boundary.
        errors.append(traceback.format_exc())
        app.quit_completely()
        app.quit()
    return GLib.SOURCE_REMOVE


GLib.timeout_add(60, advance, steps())
status = app.run(["overview-check"])
if errors:
    raise AssertionError(errors)
assert not status and app.feed is None
