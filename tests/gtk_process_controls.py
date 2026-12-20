"""Keep approved process operations alive through close, including emergency mode."""

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

installed = "--installed" in sys.argv
if installed:
    if not Path("/dev/virtio-ports/sky.results").exists() or os.environ.get("WLR_BACKENDS") != "headless":
        raise SystemExit("Use a disposable Arch guest")
    directory = Path("/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]:
    if os.getpid() != 1:
        raise SystemExit("Use a private PID namespace")
    directory = Path(__file__).resolve().parents[1] / "ui"
else:
    raise SystemExit("Use a dedicated display")
if os.geteuid() == 0 or os.environ.get("SKY_TEST_SESSION") != "isolated":
    raise SystemExit("Use a private unprivileged session")
sys.path.insert(0, str(directory))
from actions import Confirmed
from main import GLib, Monitor

app = Monitor(emergency="--emergency" in sys.argv)
errors = []
sent = threading.Event()
release = threading.Event()
adjusted = threading.Event()
deliver = threading.Event()
results = []


def wait(predicate, label):
    for _ in range(160):
        if predicate():
            return
        yield 50
    raise AssertionError((label, app.message.get_text(), app.status.get_text()))


def choose(action, worker):
    # Keyboard confirmation is covered by gtk_smoke and gtk_priority. Drive
    # the same callback here so the race under test has deterministic timing.
    controls = app.controls
    assert app.table.selection()["pid"] == worker.pid and worker.poll() is None
    with patch("controls.Gtk.AlertDialog") as alert:
        controls.request(action)
        dialog = alert.return_value
        dialog.choose.assert_called_once()
        pending = controls.pending
        assert pending.target.pid == worker.pid and pending.fd is not None
        dialog.choose_finish.return_value = 1
    return dialog, pending


def steps(worker):
    yield from wait(lambda: app.window and app.table.frame, "startup")
    app.focus_search()
    app.search.set_text(f"pid:{worker.pid}")
    yield from wait(lambda: len(app.table.rows) == 1 and app.table.rows[0]["name"] == "si-action-check",
                    "disposable target")
    app.pick_first()
    controls = app.controls
    dialog, pending = choose("terminate", worker)
    with patch("controls.Thread", side_effect=RuntimeError("thread unavailable")):
        controls.decide(dialog, None, pending)
    assert pending.fd is None and worker.poll() is None and not controls.working
    assert not app.writes.active and not app.writes.required and "未执行" in app.message.get_text()
    print("PASS failed thread startup releases the pidfd and write token", flush=True)

    def blocked_readback():
        sent.set()
        assert release.wait(15)
        raise PermissionError("simulated loss of readback access after SIGINT")

    dialog, pending = choose("interrupt", worker)
    pending.observe = blocked_readback
    if not app.emergency:
        app.keep = True
        app.record.background.update()
    controls.decide(dialog, None, pending)
    yield from wait(sent.is_set, "signal dispatch")
    assert controls.working and app.writes.required and worker.poll() is None
    app.window.close()
    yield from wait(lambda: app.writes.prompt is not None, "close prompt")
    assert not app.transferring and not app.writes.leave.get_visible()
    app.writes.abandon()
    controls.request("terminate")
    assert app.window and not app.transferring and controls.pending is None
    assert app.writes.required and pending.fd is not None
    release.set()
    yield from wait(lambda: app.writes.failed and not controls.working, "unverified result")
    detail = app.writes.detail.get_text()
    assert "已发送 SIGINT" in detail and "核对" in detail and "未执行" not in detail, detail
    assert pending.fd is None and not app.writes.active and not app.transferring
    assert worker.poll() is None
    app.writes.prompt.close()
    if not app.emergency:
        app.keep = False
        app.record.background.update()
    print("PASS close cannot abandon a sent signal or hide its uncertain result", flush=True)

    before = os.getpriority(os.PRIO_PROCESS, worker.pid)
    assert before < 19
    controls.show_nice()
    controls.nice.set_value(before + 1)
    dialog, pending = choose("nice", worker)
    confirm = pending.confirm

    def blocked_result():
        results.append(confirm())
        adjusted.set()
        assert deliver.wait(15)
        return results[0]

    pending.confirm = blocked_result
    controls.decide(dialog, None, pending)
    yield from wait(adjusted.is_set, "Nice result")
    assert len(results) == 1 and isinstance(results[0], Confirmed), results
    assert os.getpriority(os.PRIO_PROCESS, worker.pid) == before + 1 and pending.fd is None
    app.window.close()
    assert app.window and app.writes.required and controls.working
    deliver.set()
    yield 4000
    raise AssertionError("verified Nice result did not finish the deferred close")


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception as exc:
        logging.getLogger(__name__).exception("Process management check failed")
        errors.append(exc)
        release.set()
        deliver.set()
        app.quit_completely()
        app.quit()
    return GLib.SOURCE_REMOVE


code = (
    "import signal, sys; from pathlib import Path; "
    "signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "Path('/proc/self/comm').write_text('si-action-check'); sys.stdin.readline()"
)
with subprocess.Popen([sys.executable, "-IBc", code], stdin=subprocess.PIPE, process_group=0) as child:
    GLib.timeout_add(80, advance, steps(child))
    status = app.run(["process-controls-check"])
    release.set()
    deliver.set()
    child.stdin.close()
    assert child.wait(timeout=4) == 0
if errors:
    raise AssertionError("Process management check failed") from errors[0]
assert not status and deliver.is_set() and adjusted.is_set() and sent.is_set()
assert app.window is None and app.feed is None and app.transfer is None
assert not app.writes.active and not app.writes.required and not app.controls.working
print("PASS confirmed Nice result finishes deferred close", "emergency" if app.emergency else "normal")
