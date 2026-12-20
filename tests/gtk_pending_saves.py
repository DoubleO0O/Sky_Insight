"""Close with report, dashboard and login preference updates in flight."""

import hashlib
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
from report_view import ReportWindow, write_new

errors = []
report_gate = threading.Event()
report_waiting = threading.Event()
layout_gate = threading.Event()
login_gate = threading.Event()
layout_waiting = threading.Event()
login_waiting = threading.Event()
real_save = LayoutFile.save
real_change = Login.change


def delayed_report(*args, **kwargs):
    report_waiting.set()
    if not report_gate.wait(10):
        raise TimeoutError("Report could not drain")
    return write_new(*args, **kwargs)


def report_check():
    for _ in range(100):
        if app.timeline.points:
            break
        yield 50
    path = root / "sample.txt"
    path.write_bytes(b"keep")
    panel = app.report_window = ReportWindow(app, app.timeline.points)
    with patch.object(panel.pool, "submit", side_effect=RuntimeError):
        panel.prepare()
        assert panel.create.get_sensitive() and not panel.save.get_sensitive()
    panel.prepare()
    for _ in range(160):
        if panel.rendered:
            break
        yield 40
    assert panel.rendered
    original = panel.rendered
    with patch("report_view.Gtk.FileDialog") as chooser:
        panel.choose()
        dialog = chooser.return_value
        dialog.save.assert_called_once()
        panel.present_for(panel.points, archived=True)
        panel.choose()
        dialog.save.assert_called_once()
        assert panel.rendered is original and not panel.archived
        assert "完成后再导出" in app.message.get_text()
        dialog.save_finish.side_effect = GLib.Error("cancelled")
        panel.destination(dialog, None, original)
        assert not panel.choosing and panel.rendered is original
    print("PASS a pending file choice protects the approved report and cancellation releases it", flush=True)
    with patch.object(panel.pool, "submit", side_effect=MemoryError):
        panel.publish(path)
        assert panel.window.get_sensitive() and not app.writes.active and not panel.saving
    panel.publish(path)
    panel.window.close()
    report_gate.set()
    for _ in range(140):
        if not panel.saving:
            break
        yield 40
    assert not app.writes.active and "已存在" in app.message.get_text()
    print("PASS export startup retry and visible error on a dismissed report", flush=True)
    app.keep = True
    with patch.object(app, "begin_transfer") as transfer:
        for attempt in ("duplicate", "save"):
            report_gate.clear()
            report_waiting.clear()
            panel = app.report_window = ReportWindow(app, app.timeline.points)
            for _ in range(160):
                if panel.rendered:
                    break
                yield 40
            assert panel.rendered, panel.status.get_text()
            approved = panel.rendered[2]["sha256"]
            panel.publish(path)
            for _ in range(100):
                if report_waiting.is_set():
                    break
                yield 30
            assert report_waiting.is_set()
            panel.present_for(panel.points, archived=True)
            assert panel.saving and not panel.archived and panel.rendered[2]["sha256"] == approved
            assert "完成后再导出" in app.message.get_text()
            print("PASS re-export cannot replace a report being written", flush=True)
            panel.window.close()
            assert app.report_window is None
            app.window.close()
            yield 100
            assert app.writes.active and not transfer.called, "export lost during handoff"
            report_gate.set()
            for _ in range(140):
                if not app.writes.active and (app.writes.prompt or transfer.called):
                    break
                yield 40
            assert not app.writes.active
            if attempt == "duplicate":
                assert app.writes.failed and "已存在" in app.writes.detail.get_text()
                assert not transfer.called and path.read_bytes() == b"keep"
                app.writes.prompt.close()
                path.unlink()
                print("PASS report collision remains visible after closing the preview", flush=True)
            else:
                transfer.assert_called_once_with()
                assert hashlib.sha256(path.read_bytes()).hexdigest() == approved
                assert not list(root.glob(".sky-report-*"))
                print("PASS approved report fully published before background transfer", flush=True)
    app.keep = False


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
    yield from report_check()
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
        patch("report_view.write_new", delayed_report),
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
        report_gate.set()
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
