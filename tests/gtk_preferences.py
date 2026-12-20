"""Exercise saved display choices across real app restarts on a private desktop."""

import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

installed = "--installed" in sys.argv
if installed:
    if (
        os.environ.get("WLR_BACKENDS") != "headless"
        or os.environ.get("SKY_TEST_SESSION") != "isolated"
    ):
        raise SystemExit("Use a disposable headless desktop")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif (
    not os.environ.get("DISPLAY")
    or os.environ.get("SKY_INSIGHT_TEST_DISPLAY") != os.environ["DISPLAY"]
):
    raise SystemExit("Use a private X11 display")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))

phase = os.environ.get("SKY_TEST_PREFERENCE_PHASE")
if not phase:
    with tempfile.TemporaryDirectory() as temp:
        config = Path(temp) / "sky-insight" / "display.json"
        (Path(temp) / "preferences-test-only").write_text("isolated")
        for step in (
            "save",
            "restore",
            "emergency",
            "late",
            "editing",
            "slow",
            "cancel",
            "failure",
            "conflict",
            "invalid",
            "closing",
            "reset",
        ):
            before = config.read_bytes() if config.exists() else None
            if step == "closing":
                config.unlink()
            env = dict(
                os.environ,
                XDG_CONFIG_HOME=temp,
                SKY_TEST_PREFERENCE_PHASE=step,
                G_DEBUG="fatal-criticals",
            )
            subprocess.run([sys.executable, "-B", *sys.argv], check=True, env=env, timeout=22)
            after = config.read_bytes()
            if step in ("save", "closing"):
                assert b"private-filter" not in after and len(after) < 4096
                assert set(json.loads(after)) == {
                    "version",
                    "dark",
                    "binary",
                    "bits",
                    "normalized",
                    "columns",
                }
            elif step == "conflict":
                assert after == b"{broken"
            else:
                assert before == after
            print("PASS", step, flush=True)
    raise SystemExit(0)

from main import GLib, Gtk, Monitor

temp = Path(os.environ["XDG_CONFIG_HOME"])
assert (temp / "preferences-test-only").read_text() == "isolated"
if phase in ("late", "closing", "editing", "slow", "cancel", "failure"):
    import time
    from threading import Event

    from layouts import LayoutFile

    gate = Event()
    load, save = LayoutFile.load, LayoutFile.save

    def delayed_load(self):
        if self.path.name == "display.json":
            assert gate.wait(9)
        return load(self)

    def delayed_save(self, data):
        if phase == "failure":
            raise OSError("test storage failure")
        if phase == "closing":
            time.sleep(0.3)
        else:
            assert gate.wait(12)
        return save(self, data)

    if phase == "late":
        LayoutFile.load = delayed_load
    else:
        LayoutFile.save = delayed_save

app = Monitor(emergency=phase == "emergency")
errors = []


def wait(condition, description):
    for _ in range(160):
        if condition():
            return
        yield 50
    raise AssertionError(description)


def steps():
    yield from wait(lambda: app.window and app.table.frame, "no real process data")
    if app.emergency:
        assert "preferences" not in sys.modules
        assert not app.bits and app.table.binary and not app.table.normalized
        assert not app.grid.columns[8].get_visible()
        assert not app.probe and "display_settings" not in vars(app)
        app.quit_completely()
        return

    assert hasattr(app, "display_settings"), "no way to save display choices"
    settings = app.display_settings
    if phase == "late":
        assert not settings.ready and not settings.save.get_sensitive()
        app.format_checks["bits"].set_active(True)
        app.format_checks["bits"].set_active(False)
        gate.set()
    yield from wait(lambda: settings.ready, "display preferences never loaded")
    if phase == "late":
        assert not app.bits and "新调整" in settings.message.get_text()
        app.quit_completely()
        return
    if phase == "invalid":
        assert not settings.save.get_sensitive()
        assert "保留" in settings.message.get_text()
        assert not app.bits and app.table.binary and not app.table.normalized
        sequence = app.table.frame["sequence"]
        yield from wait(lambda: app.table.frame["sequence"] > sequence, "monitor stopped")
        app.quit_completely()
        return
    app.open_page("tasks")
    columns = app.grid.columns
    if phase in ("editing", "slow", "cancel", "failure"):
        frame = app.table.frame["sequence"]
        settings.save.emit("clicked")
        assert settings.saving and not settings.save.get_sensitive()
        if phase == "editing":
            app.format_checks["bits"].set_active(False)
            gate.set()
            yield from wait(lambda: not settings.saving, "saving did not complete")
            assert "后续调整尚未保存" in settings.message.get_text()
            assert not app.bits
        else:
            app.quit_completely()
            assert app.window and not app.window.get_sensitive()
            if phase == "failure":
                yield from wait(lambda: not settings.saving, "failed save did not return")
                assert "无法保存" in settings.message.get_text()
                alerts = [
                    w for w in Gtk.Window.get_toplevels() if w.get_transient_for() == app.window
                ]
                assert len(alerts) == 1
                alerts[0].close()
            else:
                yield from wait(lambda: app.writes.prompt is not None, "no slow write prompt")
                assert app.table.frame["sequence"] > frame
                if phase == "slow":
                    gate.set()
                    return
                app.writes.prompt.close()
                yield from wait(lambda: app.writes.prompt is None, "close not cancelled")
                gate.set()
                yield from wait(lambda: not settings.saving, "write did not finish after cancel")
            assert app.window and app.window.get_sensitive() and settings.save.get_sensitive()
        app.quit_completely()
        return
    if phase in ("save", "closing"):
        assert not app.bits and app.table.binary and not app.table.normalized
        assert not (Path(os.environ["XDG_CONFIG_HOME"]) / "sky-insight" / "display.json").exists()
        if not app.dark:
            app.theme_button.emit("clicked")
        app.search.set_text("private-filter")
        app.options_button.popup()
        yield 250
        for key in ("bits", "normalized", "binary"):
            check = app.format_checks[key]
            check.set_active(not check.get_active())
        app.column_checks[8].set_active(True)
        app.column_checks[6].set_active(False)
        columns[8].set_fixed_width(134)
        app.grid.view.insert_column(1, columns[8])
        assert settings.save.get_mapped() and settings.save.get_sensitive()
        settings.save.emit("clicked")
        if phase == "closing":
            app.quit_completely()
            return
        yield from wait(lambda: "已保存" in settings.message.get_text(), "no save confirmation")
        yield 250
        if installed:
            subprocess.run(["grim", "display-choices.png"], check=True, timeout=5)
        elif dest := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
            from PIL import ImageGrab

            ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(Path(dest) / "display-choices.png")
        app.options_button.popdown()
    elif phase == "reset":
        assert app.bits and app.table.normalized and not app.table.binary
        settings.defaults.emit("clicked")
        assert not app.bits and app.table.binary and not app.table.normalized
        assert not columns[8].get_visible() and columns[6].get_visible()
        assert app.grid.view.get_columns().get_item(1) == columns[1]
        assert columns[8].get_fixed_width() == 70
    elif phase in ("restore", "conflict"):
        assert app.dark and app.bits and not app.table.binary and app.table.normalized
        assert app.theme_button.get_icon_name() == "weather-clear-symbolic"
        assert app.search.get_text() == "" and not app.table.pins and not app.keep
        assert app.probe.mode == "balanced" and not app.record.recorder
        assert columns[8].get_visible() and not columns[6].get_visible()
        assert app.column_checks[8].get_active() and not app.column_checks[6].get_active()
        assert columns[8].get_fixed_width() == 134
        assert app.grid.view.get_columns().get_item(1) == columns[8]
        assert (
            app.format_checks["bits"].get_active() and not app.format_checks["binary"].get_active()
        )
        assert "整机 100%" in app.footer.get_text()
        if phase == "conflict":
            file = Path(os.environ["XDG_CONFIG_HOME"]) / "sky-insight" / "display.json"
            file.write_bytes(b"{broken")
            settings.save.emit("clicked")
            yield from wait(
                lambda: "未覆盖" in settings.message.get_text(), "external change not detected"
            )
    app.quit_completely()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - surface GTK callback failures in the runner.
        errors.append(traceback.format_exc())
        app.quit_completely()
    return GLib.SOURCE_REMOVE


scenario = steps()
GLib.timeout_add(75, advance)
code = app.run(["sky-display-test"])
if errors:
    raise AssertionError(errors)
assert code == 0 and app.feed is None and app.window is None
