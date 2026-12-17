"""Measure the selected row on a private display, including after focus moves."""

import json
import os
import subprocess
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

from PIL import Image, ImageGrab

installed = "--installed" in sys.argv
if os.environ.get("SKY_TEST_SESSION") != "isolated":
    raise SystemExit("A dedicated test session is required")
if installed:
    if os.environ.get("WLR_BACKENDS") != "headless" or not os.environ.get("WAYLAND_DISPLAY"):
        raise SystemExit("Use a private headless Wayland session")
    sys.path.insert(0, "/usr/lib/sky-insight")
    evidence = Path.cwd()
else:
    display = os.environ.get("DISPLAY")
    if not display or display != os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
        raise SystemExit("Use a private X11 display")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
    evidence = Path(os.environ["SKY_INSIGHT_TEST_EVIDENCE"])

from main import GLib, Gtk, Monitor
from partners import clock_ms

app = Monitor()
errors = []
records = []


def luminance(rgb):
    def linear(component):
        value = component / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    return sum(weight * linear(value) for weight, value in zip((0.2126, 0.7152, 0.0722), rgb))


def contrast(a, b):
    low, high = sorted((luminance(a), luminance(b)))
    return (high + 0.05) / (low + 0.05)


def labels(widget):
    if isinstance(widget, Gtk.Label):
        yield widget
    child = widget.get_first_child()
    while child:
        yield from labels(child)
        child = child.get_next_sibling()


def capture(tag, widget):
    ok, rect = widget.compute_bounds(app.window)
    assert ok and widget.get_mapped() and rect.get_width() > 300
    filename = evidence / ("selection-" + tag + ".png")
    assert not filename.exists()
    if installed:
        subprocess.run(["grim", str(filename)], check=True, timeout=5)
        with Image.open(filename) as image:
            screen = image.convert("RGB")
    else:
        screen = ImageGrab.grab(xdisplay=display).convert("RGB")
        screen.save(filename)
    y = round(rect.get_y() + rect.get_height() / 2)
    x = round(rect.get_x() + rect.get_width() * 0.65)
    assert x + 24 < screen.width and 5 <= y < screen.height - 5
    background, count = Counter(
        screen.getpixel((x + dx, y + dy)) for dx in range(24) for dy in range(-4, 4)
    ).most_common(1)[0]
    assert count >= 160, (tag, background, count)
    color = widget.get_color()
    assert color.alpha == 1
    foreground = tuple(round(channel * 255) for channel in (color.red, color.green, color.blue))
    ratio = contrast(foreground, background)
    records.append({"case": tag, "foreground": foreground, "background": background, "contrast": ratio})
    print("selection", tag, foreground, background, round(ratio, 2), flush=True)


def steps():
    end = time.monotonic() + 10
    while not (app.window and app.window.get_mapped() and app.table.latest):
        assert time.monotonic() < end
        yield 60
    if not installed:
        subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", "Sky Insight", "windowmove", "0", "0"],
            check=True,
            timeout=3,
        )
    app.open_page("links")
    panel = app.links
    panel.picker.set_selected(3)
    panel.reader.stop()
    items = [
        {"id": name, "version": "1.0", "source": "system", "state": "active"}
        for name in ("first", "chosen", "last")
    ]
    panel.loaded({"items": items, "at_ms": clock_ms(), "navigate": False})
    panel.list.selection.set_selected(1)
    yield 350
    for dark in (False, True):
        app.dark = dark
        app.theme()
        for outside in (False, True):
            target = panel.refresh if outside else panel.list.view
            assert target.grab_focus()
            yield 400
            assert panel.list.selected()["id"] == "chosen"
            assert panel.refresh.has_focus() == outside
            (selected,) = (w for w in labels(panel.list.view) if w.get_text().startswith("chosen"))
            tag = ("dark" if dark else "light") + ("-elsewhere" if outside else "-list")
            capture(tag, selected)
    with (evidence / "selection-contrast.json").open("x") as stream:
        json.dump(records, stream, indent=2)
    assert len(records) == 4 and all(record["contrast"] >= 4.5 for record in records), records
    app.window.close()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate every failure from the GTK callback.
        errors.append(traceback.format_exc())
        app.quit()
    return GLib.SOURCE_REMOVE


scenario = steps()
GLib.timeout_add(100, advance)
code = app.run(["test-selection-contrast"])
if errors:
    raise AssertionError(errors)
assert code == 0 and app.feed is None
