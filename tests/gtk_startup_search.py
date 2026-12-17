"""A real first snapshot can reach GTK after a fast search and Enter."""

import os
import sys
import traceback
from pathlib import Path

if "--installed" in sys.argv:
    if not Path("/dev/virtio-ports/sky.results").exists() or os.environ.get("WLR_BACKENDS") != "headless":
        raise SystemExit("Use the disposable Wayland test guest")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use an isolated desktop")

from main import GLib, Monitor


class DelayedFirstFrame(Monitor):
    waiting = True
    incoming = None

    def receive(self, frame):
        if self.waiting:
            self.incoming = frame
        else:
            super().receive(frame)


app = DelayedFirstFrame(emergency=True)
errors = []


def steps():
    for _ in range(100):
        if app.window and app.window.get_mapped() and app.incoming:
            break
        yield 20
    assert app.incoming and app.table.frame is None
    app.focus_search()
    query = f"pid:{os.getpid()}"
    app.search.set_text(query)
    app.search.emit("activate")
    assert not app.table.selected and not app.controls.menu.get_sensitive()
    if "--edit" in sys.argv:
        app.search.set_text(f"pid:{app.feed.child.pid}")
    if "--away" in sys.argv:
        app.hold_sort.grab_focus()
    yield 120
    app.waiting = False
    app.receive(app.incoming)
    yield 160
    if "--edit" in sys.argv or "--away" in sys.argv:
        assert not app.table.selected and not app.controls.menu.get_sensitive()
        print("PASS edited or abandoned query does not select another task")
    else:
        assert app.table.selection() and app.table.selection()["pid"] == os.getpid()
        assert len(app.table.rows) == 1 and app.grid.selection.get_selected() == 0
        print("PASS Enter before the first sample selects the requested task once")
    app.window.close()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - report GTK callback failures to the test process.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return GLib.SOURCE_REMOVE


GLib.timeout_add(25, advance, steps())
status = app.run(["test-early-search"])
if errors:
    raise AssertionError(errors)
assert not status and not app.feed
