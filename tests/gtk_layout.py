"""Check the live table after resizing in an isolated X11 session."""

import os
import subprocess
import sys
import traceback
from pathlib import Path

if not os.environ.get("DISPLAY") or os.environ["DISPLAY"] != os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    raise SystemExit("A dedicated SKY_INSIGHT_TEST_DISPLAY is required")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from main import GLib, Gtk, Monitor

app = Monitor(emergency="--emergency" in sys.argv)
errors = []


def resize(width, height):
    subprocess.run(
        ["xdotool", "search", "--onlyvisible", "--name", "Sky Insight", "windowsize", str(width), str(height)],
        check=True,
        timeout=3,
    )


def steps():
    for _ in range(80):
        if app.window and app.table.frame and app.window.get_mapped():
            break
        yield 100
    assert app.table.frame
    app.focus_search()
    for width, height in [(1366, 768), (860, 610), (683, 768), (540, 560), (1080, 690)]:
        resize(width, height)
        yield 550
        actual = app.window.get_width()
        minimum = app.window.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        print("window", width, actual, "minimum", minimum, "table", app.grid.view.get_width(), flush=True)
        if dest := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
            from PIL import ImageGrab

            shot = ImageGrab.grab(xdisplay=os.environ["DISPLAY"])
            shot.crop((0, 0, actual, app.window.get_height())).save(Path(dest) / f"table-{width}.png")
        assert minimum <= width, (width, minimum)
        for widget in (app.search, app.hold_sort, app.lock, app.controls.menu, app.grid.widget):
            ok, bounds = widget.compute_bounds(app.window)
            assert ok and widget.get_mapped()
            assert bounds.get_x() >= 0 and bounds.get_x() + bounds.get_width() <= actual, widget
            assert bounds.get_y() + bounds.get_height() <= app.window.get_height(), widget
        assert app.grid.widget.get_height() > 100
        assert app.search.get_width() > 50
    app.window.close()


it = steps()


def advance():
    try:
        GLib.timeout_add(next(it), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - re-raise GTK callback failures after the main loop.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return False


GLib.timeout_add(80, advance)
code = app.run(["layout-test"])
if errors:
    raise AssertionError(errors)
sys.exit(code)
