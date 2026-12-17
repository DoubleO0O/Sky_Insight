"""Exercise archive controls on isolated X11 or a disposable installed Wayland guest."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from contextlib import closing
from pathlib import Path

installed = "--installed" in sys.argv
if installed:
    if not Path("/dev/virtio-ports/sky.results").exists() or not os.environ.get("WAYLAND_DISPLAY"):
        raise SystemExit("Installed tests require the dedicated Arch Wayland guest")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("A dedicated test display is required")
from main import GLib, Monitor

app = Monitor()
errors = []


def wait(predicate, seconds=8):
    for _ in range(seconds * 20):
        if predicate():
            return
        yield 50
    raise AssertionError((app.record.status.get_text(), app.record.result.get_text()))


def answer(accept=True):
    yield 400
    if installed:
        keys = ["-k", "Tab", "-s", "170", "-k", "Return"] if accept else ["-k", "Escape"]
        proc = subprocess.Popen(["wtype", "-s", "220", *keys, "-s", "200"])
        yield from wait(lambda: proc.poll() is not None)
        assert proc.returncode == 0
        yield from wait(lambda: app.record.confirmation is None)
    else:
        assert not accept
        app.record.confirmation.cancel()
        yield from wait(lambda: app.record.confirmation is None)


def capture(name):
    if installed:
        subprocess.run(["grim", name + ".png"], timeout=5, check=True)
    elif dest := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
        from PIL import ImageGrab

        ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(Path(dest) / (name + ".png"))


def steps(root):
    yield from wait(lambda: app.window and app.table.frame and app.window.get_mapped())
    app.open_page("record")
    controls = app.record
    controls.root = root
    controls.period.set_selected(0)
    controls.retention.set_selected(1)
    controls.interval.set_selected(1)
    controls.refresh()
    yield 800
    assert app.timeline.minutes == 30 and app.timeline.expected_ms == 500
    assert controls.recorder is None and not list(root.iterdir())
    capture("archive-settings")
    controls.start.emit("clicked")
    yield from answer(False)
    assert controls.recorder is None and not list(root.iterdir())
    print("PASS recording disabled by default and cancel is inert", flush=True)
    if not installed:
        from archive import Policy

        frame = app.table.latest["sequence"]
        if root.stat().st_mode & 0o077:
            controls.record(Policy(period=1))
            yield from wait(lambda: controls.recorder.failure)
            yield from wait(lambda: app.table.latest["sequence"] > frame)
            assert not (root / "sky-insight-history" / "samples.sqlite3").exists()
            print(
                "PASS unprotected filesystem rejected and monitoring remains live",
                flush=True,
            )
        app.window.close()
        return
    controls.start.emit("clicked")
    yield from answer()
    yield from wait(lambda: controls.recorder and controls.recorder.written >= 3)
    rec = controls.recorder
    db = root / "sky-insight-history" / "samples.sqlite3"
    assert db.stat().st_mode & 0o777 == 0o600
    assert db.parent.stat().st_mode & 0o777 == 0o700
    assert app.record_indicator.get_visible()
    controls.pause.emit("clicked")
    yield 400
    before, seq = rec.written, app.table.latest["sequence"]
    yield 1700
    assert rec.written == before and app.table.latest["sequence"] > seq
    controls.pause.emit("clicked")
    yield from wait(lambda: rec.written > before)
    controls.stop.emit("clicked")
    yield from wait(lambda: not rec.thread.is_alive())
    assert not rec.failure
    print(
        "PASS private file, pause, resume and stop",
        rec.written,
        rec.dropped,
        flush=True,
    )
    controls.open.emit("clicked")
    yield from wait(lambda: controls.page and app.current_page == "history")
    page = app.history_page
    assert len(page.points) == rec.written and any(p.gap for p in page.points)
    assert not app.controls.menu.get_sensitive()
    page.peak()
    yield 350
    capture("archive-read")
    page.export()
    panel = app.report_window
    panel.format.set_selected(2)
    panel.create.emit("clicked")
    yield from wait(lambda: panel.rendered)
    destination = root / "report.json"
    panel.publish(destination)
    yield from wait(lambda: destination.exists() and not panel.saving)
    assert len(json.loads(destination.read_bytes())["samples"]) == rec.written
    panel.window.close()
    print("PASS read-only history, gap marker, peak and approved JSON export", flush=True)
    app.open_page("record")
    controls.delete.emit("clicked")
    yield from answer(False)
    assert controls.page

    # Replace only this temporary fixture, with an exact backup. Its stored
    # token and last row number are unchanged, but it was never previewed.
    controls.delete.emit("clicked")
    assert controls.confirmation and db.resolve().is_relative_to(root.resolve())
    backup = db.with_suffix(".restored")
    saved = db.read_bytes()
    with backup.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(saved)
    assert db.stat().st_ino != backup.stat().st_ino
    os.replace(backup, db)
    yield from answer()
    yield from wait(lambda: not controls.loading)
    assert db.read_bytes() == saved, "old confirmation changed the restored archive"
    assert not controls.page and "重新打开" in controls.result.get_text()
    print("PASS old confirmation cannot clear a restored backup", flush=True)
    controls.open.emit("clicked")
    yield from wait(lambda: controls.page and app.current_page == "history")
    assert len(controls.page.points) == rec.written
    app.open_page("record")
    controls.delete.emit("clicked")
    yield from answer()
    yield from wait(lambda: not controls.loading and controls.page is None)
    controls.open.emit("clicked")
    yield from wait(lambda: not controls.loading)
    assert "尚无" in controls.result.get_text()
    print("PASS cancel and confirm clearing only this test archive", flush=True)

    # Only the fresh test database under TemporaryDirectory is touched here.
    # Stop the writer before simulating damage to its retention metadata.
    controls.start.emit("clicked")
    yield from answer()
    yield from wait(lambda: controls.recorder is not rec and controls.recorder.written >= 3)
    seeded = controls.recorder
    controls.stop.emit("clicked")
    yield from wait(lambda: not seeded.thread.is_alive())
    assert not seeded.failure and db.resolve().is_relative_to(root.resolve())
    with closing(sqlite3.connect(db, isolation_level=None)) as connection:
        connection.execute("UPDATE samples SET clock=999999999 WHERE id=(SELECT max(id) FROM samples)")
    damaged = db.read_bytes()
    controls.circular.set_active(True)
    controls.span.set_selected(0)
    controls.start.emit("clicked")
    yield from answer()
    yield from wait(lambda: controls.recorder is not seeded and controls.recorder.failure)
    yield from wait(lambda: "未覆盖" in controls.status.get_text())
    seq = app.table.latest["sequence"]
    yield from wait(lambda: app.table.latest["sequence"] > seq)
    assert not controls.recorder.active and controls.recorder.written == 0
    assert db.read_bytes() == damaged
    capture("archive-damage")
    controls.open.emit("clicked")
    yield from wait(lambda: controls.page and app.current_page == "history")
    assert len(controls.page.points) == seeded.written
    assert db.read_bytes() == damaged
    print(
        "PASS damaged retention clock stops writes, preserves bytes, live sampling and recovery", flush=True
    )
    app.window.close()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - surface GTK callback failures.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return False


with tempfile.TemporaryDirectory() as temp:
    scenario = steps(Path(temp))
    GLib.timeout_add(100, advance)
    code = app.run(["archive-test"])
if errors:
    raise AssertionError(errors)
assert not code and app.feed is None
