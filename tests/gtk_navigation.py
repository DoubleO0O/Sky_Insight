"""Check initial work, first navigation, reuse and teardown on a private display."""

import os
import sys
import traceback
from pathlib import Path

installed = "--installed" in sys.argv
if installed:
    if (
        not Path("/dev/virtio-ports/sky.results").exists()
        or os.environ.get("WLR_BACKENDS") != "headless"
    ):
        raise SystemExit("Use a disposable Arch guest")
    directory = Path("/usr/lib/sky-insight")
elif (
    os.environ.get("DISPLAY")
    and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]
):
    directory = Path(__file__).resolve().parents[1] / "ui"
else:
    raise SystemExit("Use a dedicated display")
sys.path.insert(0, str(directory))
from main import GLib, Gtk, Monitor

app = Monitor()
errors = []
views = {
    "history": "timeline_view",
    "devices": "device_view",
    "management": "management",
    "dashboard": "dashboard",
    "links": "partner_view",
}


def wait(predicate, description):
    for _ in range(180):
        if predicate():
            return
        yield 50
    raise AssertionError(description)


def check_initial():
    assert not (loaded := set(views.values()).intersection(sys.modules)), loaded
    assert all(app.stack.get_child_by_name(name) is None for name in views)


def steps():
    yield from wait(
        lambda: app.window and app.window.get_mapped() and app.table.frame,
        "no live frame",
    )
    assert app.current_page == "overview" and len(app.nav_buttons) == 8
    check_initial()
    app.focus_search()
    app.search.set_text(f"pid:{os.getpid()}")
    app.pick_first()
    assert app.table.selection()["pid"] == os.getpid()
    yield from wait(lambda: len(app.timeline.points) >= 2, "timeline stopped")
    check_initial()
    print(
        "PASS first search and sampling without constructing secondary views",
        flush=True,
    )
    if "--close-early" in sys.argv:
        app.error("test interruption")
        check_initial()
        app.quit_completely()
        return
    if not installed:
        app.window.set_default_size(740, 620)
        yield from wait(lambda: 0 < app.window.get_width() < 850, "narrow window")
    pages = {}
    for name, module in views.items():
        app.nav_buttons[name].set_active(True)
        yield 100
        assert module in sys.modules and app.current_page == name
        assert app.stack.get_visible_child_name() == name
        pages[name] = app.stack.get_visible_child()
        if name == "history" and not installed:
            assert (
                app.history_page.details.get_orientation() == Gtk.Orientation.VERTICAL
            )
    app.open_page("overview")
    for name, widget in pages.items():
        app.open_page(name)
        assert app.stack.get_visible_child() is widget
    app.open_page("record")
    app.record.retention.set_selected(1)
    assert app.history_page.minutes.get_selected() == 1 and app.timeline.minutes == 30
    print("PASS navigation, sizing, retained state and single construction", flush=True)
    app.quit_completely()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate failures out of the GTK main loop.
        errors.append(traceback.format_exc())
        app.quit_completely()
        app.quit()
    return GLib.SOURCE_REMOVE


GLib.timeout_add(60, advance, steps())
code = app.run(["navigation-check"])
if errors:
    raise AssertionError(errors)
assert not code and app.feed is None and app.probe is None
if "--close-early" in sys.argv:
    check_initial()
    print("PASS error and exit do not construct unused views")
