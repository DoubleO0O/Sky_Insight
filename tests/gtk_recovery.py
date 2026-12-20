"""A lost or stalled sampler must not leave actionable stale rows on screen."""

import logging
import os
import subprocess
import sys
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
from main import GLib, Monitor

app = Monitor(emergency="--emergency" in sys.argv)
errors = []


def wait(condition, message):
    for _ in range(150):
        if condition():
            return
        yield 60
    raise AssertionError((message, app.status.get_text()))


def steps(worker):
    yield from wait(lambda: app.window and app.table.frame, "no initial frame")
    app.focus_search()
    app.search.set_text(f"pid:{worker.pid}")
    yield from wait(lambda: len(app.table.rows) == 1 and app.table.rows[0]["pid"] == worker.pid, "search")
    app.pick_first()
    app.toggle_lock()
    selected = app.table.selected
    if not app.emergency:
        app.record.interval.set_selected(1)
        app.dashboard.open("mini")
        yield from wait(lambda: len(app.timeline.points) >= 3, "no history")
    app.controls.request("terminate")
    yield from wait(lambda: app.controls.pending, "no pending confirmation")
    yield 150
    old = app.feed
    old.send("quit")
    yield from wait(lambda: old.child.poll() is not None, "sampler did not exit")
    yield 300
    app.render()
    assert "F5" in app.status.get_text(), app.status.get_text()
    assert not app.controls.menu.get_sensitive() and app.controls.pending is None
    assert worker.poll() is None and app.table.selected == selected
    if not app.emergency:
        assert not app.record.background.sampling.action.get_state().unpack()
        assert not app.inspect.get_sensitive()
        assert app.dashboard.windows[0].board.tiles[0].number.get_text() == "已过期"
        before = len(app.timeline.points)
    print("PASS stopped stream cancels pending action and invalidates old readings", flush=True)
    # A real replacement engine starts, but there are no threads for its
    # reader. Only this fixture's engine should exit, and F5 must remain usable.
    created = []
    spawn = subprocess.Popen

    def capture(*args, **kwargs):
        process = spawn(*args, **kwargs)
        created.append(process)
        return process

    with patch("feed.Thread", side_effect=RuntimeError), patch("feed.subprocess.Popen", capture):
        app.refresh()
        yield from wait(lambda: created and not app.restarting, "retry failed to finish")
    assert len(created) == 1 and created[0].poll() is not None
    assert created[0].stdin.closed and created[0].stdout.closed
    assert app.feed is None and worker.poll() is None and "重新启动" in app.status.get_text()
    print("PASS thread exhaustion reaps the real replacement engine and permits retry", flush=True)
    app.freeze.set_active(True)
    app.refresh()
    yield from wait(lambda: app.feed and app.feed is not old and app.table.latest is not None
                    and app.controls.pending is None and "已暂停" in app.status.get_text(), "manual restart")
    assert app.table.selected == app.table.locked == selected
    assert app.table.frame["sequence"] <= 2 and app.table.frozen and worker.poll() is None
    if not app.emergency:
        assert len(app.timeline.points) > before and app.timeline.points[before].gap
        assert app.record.background.sampling.action.get_state().unpack()["period_ms"] == 500
        assert app.dashboard.windows[0].board.tiles[0].number.get_text() != "已过期"
    app.freeze.set_active(False)
    assert app.controls.menu.get_sensitive()
    assert app.table.selection()["pid"] == worker.pid
    print("PASS manual restart retains identity, pause, interval and a real discontinuity", flush=True)
    if installed:
        import signal

        old = app.feed
        old.child.send_signal(signal.SIGSTOP)
        yield from wait(lambda: "F5" in app.status.get_text(), "stalled engine")
        assert not app.controls.menu.get_sensitive()
        ticks = []
        GLib.timeout_add(50, lambda: ticks.append(True) or False)
        app.refresh()
        yield 160
        assert ticks
        yield from wait(lambda: app.feed is not old and old.child.poll() is not None
                        and app.controls.menu.get_sensitive(), "reap frozen child")
        assert worker.poll() is None
        print("PASS stalled sampler timeout and responsive restart", flush=True)
    app.quit_completely()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception as exc:
        logging.getLogger(__name__).exception("GTK interaction failed")
        errors.append(exc)
        app.quit_completely()
        app.quit()
    return GLib.SOURCE_REMOVE


with subprocess.Popen([sys.executable, "-IBc", "import sys; sys.stdin.readline()"], stdin=subprocess.PIPE) as child:
    GLib.timeout_add(80, advance, steps(child))
    code = app.run(["recovery-check"])
    child.stdin.close()
    assert child.wait(timeout=4) == 0
if errors:
    raise AssertionError("GTK interaction failed") from errors[0]
assert code == 0 and app.feed is None
