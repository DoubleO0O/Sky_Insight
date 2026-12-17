"""Exercise the GTK layout editor and installed multi-output Wayland screens."""

import faulthandler
import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

installed = "--installed" in sys.argv
if installed:
    if not Path("/dev/virtio-ports/sky.results").exists() or os.environ.get("WLR_BACKENDS") != "headless":
        raise SystemExit("Use only the disposable Arch test guest with headless outputs")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use a private test display")
from main import GLib, Monitor

app = Monitor()
errors = []


def wait(predicate, message):
    for _ in range(120):
        if predicate():
            return
        yield 50
    raise AssertionError(message)


def capture(name):
    if installed:
        subprocess.run(["grim", name + ".png"], timeout=6, check=True)
    elif dest := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
        from PIL import ImageGrab

        ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(Path(dest) / (name + ".png"))


def sway(*args):
    data = json.loads(subprocess.check_output(["swaymsg", "-r", *args], timeout=5))
    if args[0] != "-t":
        assert all(item["success"] for item in data), data
    return data


def placement(screen):
    surface = screen.window.get_surface()
    output = surface.get_display().get_monitor_at_surface(surface)
    return output.get_connector() if output else None


def drag(board):
    coords = []
    for tile in board.tiles[:2]:
        ok, rect = tile.widget.compute_bounds(app.window)
        assert ok
        coords.append((int(rect.get_x() + 45), int(rect.get_y() + 45)))
    start, end = coords
    args = ["xdotool", "mousemove", *map(str, start), "sleep", ".15", "mousedown", "1", "sleep", ".25"]
    for i in range(1, 10):
        args += ["mousemove", *(str(int(a + (b-a) * i / 9)) for a, b in zip(start, end, strict=True)),
                 "sleep", ".07"]
    args += ["sleep", ".25", "mouseup", "1"]
    task = subprocess.Popen(args)
    yield from wait(lambda: task.poll() is not None, "drag timed out")
    assert task.returncode == 0


def steps():
    if "--restored" in sys.argv:
        yield from wait(lambda: len(app.get_windows()) >= 2, "automatic restore did not open a window")
    yield from wait(lambda: app.window and app.table.frame and not app.dashboard.busy, "startup")
    page = app.dashboard
    if "--restored" in sys.argv:
        yield from wait(lambda: len(page.windows) == 1 and page.windows[0].window.get_mapped(),
                        "window not restored in new application")
        resumed = page.windows[0]
        assert resumed.profile["name"] == "测试布局"
        assert resumed.profile["cards"][1]["view"] == "number"
        if installed:
            yield from wait(lambda: resumed.window.is_fullscreen() and
                            placement(resumed) == resumed.profile["monitor"], "restored on wrong output")
        capture("panel-restored")
        print("PASS window and edited profile restored in a fresh process", flush=True)
        app.window.close()
        return
    app.open_page("dashboard")
    yield 1200
    assert len(page.board.tiles) == 6 and not page.windows
    capture("panel-editor")
    original = page.profile["cards"][0]["metric"]
    if installed:
        page.reorder(0, 1)
    else:
        yield from drag(page.board)
    yield from wait(lambda: page.profile["cards"][1]["metric"] == original, "reorder did not take effect")
    print("PASS card ordering", "keyboard path" if installed else "XTest drag", flush=True)
    page.duplicate()
    page.name.set_text("测试布局")
    page.rename()
    page.select(1)
    page.dimensions.set_selected(3)
    page.mode.set_selected(1)
    page.opacity.set_value(80)
    page.rate.set_selected(1)
    assert page.profile["cards"][1]["view"] == "number"
    assert page.profile["cards"][1]["w"] == page.profile["cards"][1]["h"] == 2
    assert page.data["profiles"][0]["cards"][1]["w"] == 1
    assert page.profile["opacity"] == 80 and page.profile["refresh"] == 2
    first = app.feed.child.pid
    page.open("window")
    page.open("mini")
    yield 850
    assert len(page.windows) == 2 and all(screen.window.get_mapped() for screen in page.windows)
    assert len(page.windows[1].board.tiles) == 2
    mini = page.windows[1]
    view = mini.board.widget.get_parent()
    assert mini.board.widget.get_height() <= view.get_height(), (
        "mini window hides cards", mini.board.widget.get_height(), view.get_height())
    assert app.feed.child.pid == first and all(w.controller.app.feed is app.feed for w in page.windows)
    print("PASS resize, mode, opacity, independent profile, mini window and shared feed", flush=True)
    capture("panel-windows")
    page.close_windows()
    yield 300
    assert not page.windows
    if installed:
        primary = sway("-t", "get_outputs")[0]["name"]
        sway("create_output")
        new_outputs = [o["name"] for o in sway("-t", "get_outputs") if o["name"] != primary]
        assert len(new_outputs) == 1, new_outputs
        second = new_outputs[0]
        yield from wait(lambda: second in page.output_ids and primary in page.output_ids,
                        "secondary connector missing from editor")
        print("monitor names", page.output_ids, flush=True)
        sway("output", second, "mode", "1366x768", "pos", "1920", "0")
        yield 750
        print("requesting secondary fullscreen", flush=True)
        page.outputs_picker.set_selected(page.output_ids.index(second))
        page.open("fullscreen")
        monitor = page.windows[0]
        yield from wait(lambda: monitor.window.is_fullscreen() and placement(monitor) == second, "not on requested output")
        print("secondary mapped, switching profile", flush=True)
        page.profiles.set_selected(1)
        page.outputs_picker.set_selected(page.output_ids.index(primary))
        page.open("fullscreen")
        other = page.windows[1]
        yield from wait(lambda: other.window.is_fullscreen() and placement(other) == primary, "primary not fullscreen")
        assert other.profile is not monitor.profile
        yield 500
        capture("panel-dual")
        print("PASS independent fullscreen layouts on two outputs", flush=True)
        other.window.close()
        yield 300
        sway("output", second, "disable")
        yield from wait(lambda: second not in page.output_ids and monitor.missing, "missing disconnect signal")
        yield from wait(lambda: placement(monitor) == primary and not monitor.window.is_fullscreen(), "screen stranded")
        capture("panel-return")
        sway("output", second, "enable")
        yield from wait(lambda: not monitor.missing and placement(monitor) == second and monitor.window.is_fullscreen(),
                        "reconnect did not restore fullscreen")
        print("PASS visible fallback and reconnection", flush=True)
    else:
        page.open("window")
        original = page.data["selected"]
        page.profiles.set_selected(1)
        yield 150
        assert page.profile is not page.windows[0].profile
        page.profiles.set_selected(original)
        yield 150
        assert page.profile is page.windows[0].profile
    page.restore.set_active(True)
    page.save_button.emit("clicked")
    yield from wait(lambda: page.save_button.get_sensitive(), "save pending")
    assert page.file.path.is_file(), page.message.get_text()
    restored = json.loads(page.file.path.read_bytes())
    assert restored["restore"] and len(restored["windows"]) == 1
    print("PASS saved windows and profiles", flush=True)
    app.window.close()


def advance(scenario):
    try:
        GLib.timeout_add(next(scenario), advance, scenario)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - report every GTK callback failure.
        errors.append(traceback.format_exc())
        if app.window:
            capture("panel-error")
            app.window.close()
        app.quit()
    return False


def run():
    faulthandler.dump_traceback_later(35 if installed else 18, exit=True)
    scenario = steps()
    GLib.timeout_add(100, advance, scenario)
    code = app.run(["panels-test"])
    faulthandler.cancel_dump_traceback_later()
    if errors:
        raise AssertionError(errors)
    assert not code and app.feed is None and not app.dashboard.windows


if "--restored" in sys.argv:
    run()
else:
    with tempfile.TemporaryDirectory() as temp:
        os.environ["XDG_CONFIG_HOME"] = temp
        run()
        subprocess.run([sys.executable, "-B", *sys.argv, "--restored"], check=True, timeout=45)
