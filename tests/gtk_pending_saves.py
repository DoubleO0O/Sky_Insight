"""Close with real dashboard and login preference updates in flight."""

import os
import sys
import tempfile
import threading
import traceback
from pathlib import Path
from unittest.mock import patch

installed = "--installed" in sys.argv
if installed:
    if (
        os.environ.get("WLR_BACKENDS") != "headless"
        or os.environ.get("SKY_TEST_SESSION") != "isolated"
        or not Path("/dev/virtio-ports/sky.results").exists()
    ):
        raise SystemExit("Use a disposable Arch desktop")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get(
    "SKY_INSIGHT_TEST_DISPLAY"
):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use a private desktop")

from layouts import LayoutFile
from login import Login
from main import GLib, Monitor

errors = []
layout_gate = threading.Event()
login_gate = threading.Event()
layout_waiting = threading.Event()
login_waiting = threading.Event()
real_save = LayoutFile.save
real_change = Login.change


def delayed_save(self, data):
    assert self.path == root / "sky-insight" / "screens.json"
    layout_waiting.set()
    if not layout_gate.wait(10):
        raise TimeoutError("GTK did not make progress while closing")
    real_save(self, data)


def delayed_change(self, enabled):
    assert self.path == root / "sky-insight" / "login-enabled" and not enabled
    if refuse.is_set():
        raise PermissionError("simulated read-only directory")
    login_waiting.set()
    if not login_gate.wait(10):
        raise TimeoutError("Login choice did not drain")
    real_change(self, enabled)


def steps():
    for _ in range(160):
        if (
            app.window
            and app.table.frame
            and not app.dashboard.busy
            and (not installed or app.record.background.at_login)
        ):
            break
        yield 50
    app.open_page("dashboard")
    board = app.dashboard
    assert not board.busy and board.save_button.get_sensitive()
    if installed:
        login = app.record.background
        assert login.at_login and login.startup.get_sensitive()
        refuse.set()
        login.startup.emit("clicked")
        app.quit_completely()
        for _ in range(100):
            if app.writes.prompt:
                break
            yield 50
        assert app.writes.failed and app.writes.prompt
        assert Login().active() and login.at_login is None
        assert "重新核对" in login.startup.get_label()
        app.writes.prompt.close()
        refuse.clear()
        login.startup.emit("clicked")
        for _ in range(100):
            if login.at_login:
                break
            yield 50
        assert login.at_login and login.startup.get_sensitive() and Login().active()
        print("PASS denied login opt-out, no false success, explicit recheck", flush=True)
    board.name.set_text("关窗测试")
    board.save_button.emit("clicked")
    if installed:
        login.startup.emit("clicked")
    for _ in range(100):
        if layout_waiting.is_set() and (not installed or login_waiting.is_set()):
            break
        yield 50
    assert layout_waiting.is_set() and (not installed or login_waiting.is_set())
    print("TEST delayed profile save, also testing login:", installed, flush=True)
    GLib.timeout_add(300, layout_gate.set)
    if installed:
        GLib.timeout_add(820, login_gate.set)
    app.quit_completely()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - forward GTK errors to the runner.
        errors.append(traceback.format_exc())
        app.quit()
    return GLib.SOURCE_REMOVE


with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    refuse = threading.Event()
    os.environ["XDG_CONFIG_HOME"] = temp
    if installed:
        Login().change(True)
    app = Monitor()
    scenario = steps()
    with (
        patch.object(LayoutFile, "save", delayed_save),
        patch.object(Login, "change", delayed_change),
    ):
        GLib.timeout_add(80, advance)
        code = app.run(["sky-pending-saves"])
        result = {
            "screen_saved": (root / "sky-insight" / "screens.json").is_file(),
            "sampler_released": app.feed is None,
        }
        if installed:
            result["opt_out_saved"] = not Login().active()
        print("TEST at application return", result, flush=True)
        layout_gate.set()
        login_gate.set()
        for worker in threading.enumerate():
            if worker.name in ("sky-screens-save", "sky-login"):
                worker.join(timeout=5)
    if errors:
        raise AssertionError(errors)
    assert code == 0 and all(result.values()), result
    assert LayoutFile().load()["profiles"][0]["name"] == "关窗测试"
    print(
        "PASS layout persisted" + (" and login opt-out verified" if installed else ""), flush=True
    )
