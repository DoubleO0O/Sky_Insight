"""Check only disposable child processes on an isolated installed Wayland desktop."""

import logging
import os
import subprocess
import sys
from pathlib import Path

if (os.geteuid() == 0 or not Path("/dev/virtio-ports/sky.results").exists()
        or os.environ.get("WLR_BACKENDS") != "headless" or os.environ.get("SKY_TEST_SESSION") != "isolated"
        or "--installed" not in sys.argv):
    raise SystemExit("Run only in the disposable Wayland acceptance guest")
sys.path.insert(0, "/usr/lib/sky-insight")
from main import GLib, Monitor

app = Monitor()
errors = []


def child():
    return subprocess.Popen(
        [sys.executable, "-IBc", ("from pathlib import Path; import sys; "
                                  "Path('/proc/self/comm').write_text('si-priority'); sys.stdin.readline()")],
        stdin=subprocess.PIPE, process_group=0)


def wait(predicate, clue):
    for _ in range(155):
        if predicate():
            return
        yield 60
    raise AssertionError((clue, app.message.get_text()))


def steps(first, other):
    yield from wait(lambda: app.window and app.table.frame, "startup")
    app.focus_search()
    app.search.set_text(f"pid:{first.pid}")
    yield from wait(lambda: len(app.table.rows) == 1 and app.table.rows[0]["name"] == "si-priority", "child")
    app.pick_first()
    controls = app.controls
    before = os.getpriority(os.PRIO_PROCESS, first.pid)
    second = os.getpriority(os.PRIO_PROCESS, other.pid)
    assert before <= 14
    for accept in (False, True):
        controls.menu.popup()
        yield 350
        assert controls.nice_for == (app.table.selected, before) and not controls.adjust.get_sensitive()
        controls.nice.set_value(before + 5)
        assert controls.adjust.get_sensitive()
        controls.adjust.emit("clicked")
        yield from wait(lambda: controls.pending is not None, "target confirmation")
        yield 420
        if not accept:
            subprocess.run(["grim", "priority-confirm.png"], check=True, timeout=5)
        keys = ["-k", "Tab", "-s", "170", "-k", "Return"] if accept else ["-k", "Escape"]
        writer = subprocess.Popen(["wtype", "-s", "200", *keys])
        yield from wait(lambda w=writer: w.poll() is not None and not controls.pending and not controls.working,
                        "confirmation")
        assert writer.returncode == 0
        expected = before + 5 if accept else before
        assert os.getpriority(os.PRIO_PROCESS, first.pid) == expected, app.message.get_text()
        assert os.getpriority(os.PRIO_PROCESS, other.pid) == second
        yield from wait(lambda value=expected: app.table.selection()["nice"] == value, "sampler readback")
        print("PASS Nice", "confirmed" if accept else "cancelled", before, expected, "peer", second, flush=True)
    assert "已确认" in app.message.get_text()
    subprocess.run(["grim", "priority-verified.png"], check=True, timeout=5)
    app.window.close()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception as exc:
        logging.getLogger(__name__).exception("GTK interaction failed")
        errors.append(exc)
        if app.window:
            app.window.close()
        app.quit()
    return False


with child() as first, child() as other:
    GLib.timeout_add(100, advance, steps(first, other))
    result = app.run(["priority-test"])
    first.stdin.close()
    other.stdin.close()
    assert not first.wait(timeout=3) and not other.wait(timeout=3)
if errors:
    raise AssertionError("GTK interaction failed") from errors[0]
assert not result and app.feed is None
