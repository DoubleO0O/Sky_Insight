"""Drive a real GTK window with XTest, only inside a dedicated test display."""
import os
import secrets
import subprocess
import sys
import traceback
from pathlib import Path
from unittest.mock import patch

if os.environ.get("SKY_INSIGHT_TEST_DISPLAY") != os.environ.get("DISPLAY") or not os.environ.get("DISPLAY"):
    raise SystemExit("Set SKY_INSIGHT_TEST_DISPLAY to a dedicated, isolated X11 DISPLAY first")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from main import GLib, Monitor

probe = "si" + secrets.token_hex(5)
child = subprocess.Popen([sys.executable, "-c", """
import sys
from pathlib import Path
Path('/proc/self/comm').write_text(sys.argv[1])
print('ready',flush=True)
sys.stdin.readline()
""", probe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert child.stdout.readline().strip() == "ready"
emergency = "--emergency" in sys.argv
if emergency and (os.getpid() != 1 or os.geteuid() == 0):
    child.stdin.close()
    child.wait(timeout=3)
    raise SystemExit("emergency action test requires a dedicated unprivileged PID namespace")
app = Monitor(emergency=emergency)
checks = []
failed = []


def xdo(*args):
    subprocess.run(["xdotool", *args], check=True, timeout=3)


def key(name):
    xdo("key", "--clearmodifiers", name)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    checks.append(message)
    print("PASS", message, flush=True)


def snapshot(label):
    if path := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
        from PIL import ImageGrab
        window = app.window
        shot = ImageGrab.grab(xdisplay=os.environ["DISPLAY"])
        shot.crop((0, 0, window.get_width(), window.get_height())).save(Path(path) / (label + ".png"))


def steps():
    for _ in range(100):
        if app.window and app.table.frame and app.window.get_mapped():
            break
        yield 100
    check(app.window and app.table.frame, "native window has live procfs data")
    if emergency:
        check(app.probe is None, "no hardware probing during emergency startup")
    else:
        check(app.probe is not None, "normal process table shares a hardware probe")
    xdo("search", "--onlyvisible", "--name", "Sky Insight", "windowfocus", "--sync")
    yield 150
    key("ctrl+f")
    yield 130
    xdo("type", "--delay", "30", probe)
    yield 340
    check(len(app.table.rows) == 1 and app.table.rows[0]["pid"] == child.pid, "unique worker found by typing its name")
    key("Return")
    yield 250
    check(app.table.selection() and app.table.selection()["pid"] == child.pid, "Return selects the real worker")
    if not emergency:
        key("ctrl+i")
        yield 350
        check(app.inspector is not None and app.inspector.key == app.table.selected, "details follow process identity")
        for i, field in enumerate(("executable", "memory", "files", "connections")):
            app.inspector.tab_picker.set_selected(i)
            for _ in range(80):
                if field in app.inspector.data:
                    break
                yield 60
            check(field in app.inspector.data, "process details " + field)
        app.inspector.window.close()
        yield 150
        xdo("search", "--onlyvisible", "--name", "Sky Insight", "windowfocus", "--sync")
    key("ctrl+l")
    yield 250
    check(app.table.hold_order, "keyboard paused sorting")
    before = app.table.frame["sequence"]
    yield 1200
    check(app.table.frame["sequence"] > before and app.table.rows[0]["cpu"] is not None, "live numbers while sorting paused")
    snapshot("emergency-selected" if emergency else "worker-selected")
    key("ctrl+p")
    yield 200
    frozen = app.table.frame["sequence"]
    yield 1300
    check(app.table.frozen and app.table.frame["sequence"] == frozen and app.table.latest["sequence"] > frozen,
          "refresh pause freezes the display only")
    key("F5")
    yield 500
    step = app.table.frame["sequence"]
    yield 1200
    check(step > frozen and app.table.frame["sequence"] == step, "manual step paints one frame")
    key("ctrl+p")
    yield 200
    if os.getpid() == 1 and os.geteuid() != 0:
        app.controls.request("terminate")
        yield 200
        stale = app.controls.pending
        check(stale is not None, "action opens for the tracked instance")
        if emergency:
            app.freeze.set_active(True)
        else:
            app.open_page("history")
        yield 250
        check(app.controls.pending is None and stale.fd is None and child.poll() is None,
              "leaving the live list revokes the pending confirmation")
        if emergency:
            app.freeze.set_active(False)
        else:
            app.open_page("tasks")
        yield 250
        app.controls.request("pause")
        yield 200
        stale = app.controls.pending
        check(stale is not None, "fresh confirmation requires a new request")
        app.search.set_text("pid:0")
        yield 400
        check(not app.table.rows and app.controls.pending is None and stale.fd is None
              and child.poll() is None, "filtering the target out also releases its handle")
        app.search.set_text(probe)
        yield 350
        app.pick_first()
        yield 150
        xdo("search", "--onlyvisible", "--name", "Sky Insight", "windowfocus", "--sync")
    if emergency:
        key("ctrl+e")
        yield 350
        check(app.controls.pending is not None, "safe confirmation opens")
        key("Escape")
        yield 350
        check(app.controls.pending is None and child.poll() is None, "keyboard cancellation preserves target")
        xdo("search", "--onlyvisible", "--name", "Sky Insight", "windowfocus", "--sync")
        key("ctrl+e")
        yield 350
        check(app.controls.pending is not None, "reconfirmed exact process")
        key("Tab")
        yield 150
        key("Return")
        yield 1000
        check(child.poll() == -15, "confirmed only the selected worker terminated")
        xdo("search", "--onlyvisible", "--name", "Sky Insight", "windowfocus", "--sync")
    else:
        key("ctrl+k")
        yield 200
        key("ctrl+d")
        yield 200
        check(app.table.selected == app.table.locked and app.table.selected in app.table.pins,
              "lock and pin the same live instance")
        app.freeze.set_active(True)
        held = app.table.frame
        app.open_page("history")
        history = app.history_page
        for _ in range(60):
            if any(t.key(p.boot) == app.table.selected and t.pinned
                   for p in app.timeline.points for t in p.tasks):
                break
            yield 75
        history.lookup.set_text(str(child.pid))
        history.lookup.emit("activate")
        name = history.rankings[0][0]
        check(probe in name.get_text() and "已退出" not in name.get_text(),
              "recorded worker is live while the process list is paused")
        child.stdin.close()
        check(child.wait(timeout=3) == 0, "worker exits voluntarily")
        for _ in range(60):
            if "已退出" in name.get_text():
                break
            yield 75
        check(app.table.frame is held and app.table.selected in app.table.live
              and "已退出" in name.get_text() and probe in name.get_text(),
              "history sees a real exit while the process list stays paused")
        history.lookup.set_text("")
        history.resume()
        app.open_page("tasks")
        app.freeze.set_active(False)
    yield 1300
    check(app.table.selection().get("exited") and app.table.order[0] == app.table.selected, "selected row becomes inactive in place")
    check(not app.controls.menu.get_sensitive(), "exited task cannot be targeted")
    if not emergency:
        check(not app.inspect.get_sensitive() and app.pin.get_sensitive() and app.lock.get_sensitive()
              and app.pin.get_label() == "取消关注" and app.lock.get_label() == "解除锁定",
              "existing lock and pin can still be released after exit")
        key("ctrl+k")
        yield 200
        key("ctrl+d")
        yield 200
        check(not app.table.pins and app.table.locked is None, "release the departed row")
    check(not app.pin.get_sensitive() and not app.lock.get_sensitive(),
          "cannot start tracking an exited instance")
    check("线程" not in app.info.get_text() and "已退出" in app.info.get_text()
          and app.table.fields(0)[3:6] == ("—", "—", "—"), "no stale readings after exit")
    key("ctrl+d")
    key("ctrl+k")
    yield 250
    check(not app.table.pins and app.table.locked is None, "keyboard cannot re-pin an exited task")
    snapshot("emergency-exited" if emergency else "worker-exited")
    key("ctrl+l")
    yield 200
    check(not app.table.hold_order, "order resumed")
    key("ctrl+f")
    yield 150
    key("ctrl+a")
    key("BackSpace")
    yield 300
    check(len(app.table.live) > 1 and all(p["pid"] != child.pid for p in app.table.live.values()), "worker no longer appears live")
    if not emergency:
        for view, index in (("apps", 1), ("tree", 2), ("tasks", 0)):
            app.process_view.set_selected(index)
            yield 150
            check(app.table.view == view and len(app.table.rows) >= len(app.table.live),
                  "all visible processes retained in " + view)
            snapshot("tasks-" + view)
        key("ctrl+4")
        yield 350
        check(app.current_page == "devices" and len(app.devices.cpu_cells) == len(app.table.latest["cores"]),
              "hardware page contains each live CPU")
        snapshot("devices")
        for page in range(1, 5):
            app.devices.tabs.set_selected(page)
            yield 200
            check(app.devices.groups.layout is not None, f"device tab {page} renders")
            snapshot(f"devices-{page}")
        hw = dict(app.probe.snapshot(), sensors=[
            {"chip": "nvme", "controller": f"nvme{i}", "hwmon": f"hwmon{i + 4}", "name": "Composite",
             "source": "temp1_input", "unit": "°C", "value": value}
            for i, value in enumerate((43, 57))
        ])
        with patch.object(app.probe, "snapshot", return_value=hw):
            app.devices.show()
            yield 150
            cells = app.devices.groups.cells
            notes = [cell for cell in cells if "temp1_input" in cell.get_text()]
            check(len(notes) == 2 and all(f"nvme{i} · hwmon{i + 4}" in cell.get_text()
                  and cell.get_tooltip_text() == cell.get_text() for i, cell in enumerate(notes)),
                  "separate controller labels on identical sensor channels (fixture)")
            snapshot("devices-twin-sensors")
        app.devices.mode.set_selected(3)
        yield 250
        check(app.probe.mode == "off" and not app.probe.snapshot().get("cards"), "GPU disable discards previous values")
    key("ctrl+q")
    yield 900
    raise AssertionError("window did not close")


sequence = steps()


def advance():
    try:
        delay = next(sequence)
        GLib.timeout_add(delay, advance)
    except Exception:  # noqa: BLE001 - propagate GTK callback failures to the test driver.
        failed.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return GLib.SOURCE_REMOVE


GLib.timeout_add(100, advance)
try:
    result = app.run(["sky-insight-test"])
finally:
    if not child.stdin.closed:
        child.stdin.close()
    child.wait(timeout=3)
if failed:
    raise SystemExit(failed[0])
check(result == 0 and app.feed is None and app.window is None, "window and sampler fully closed")
print(len(checks), "real interaction checks")
