"""Close a real GTK window with the first SQLite write still pending."""

import os
import sys
import tempfile
import threading
import traceback
from pathlib import Path
from unittest.mock import patch

if "--installed" in sys.argv:
    if (
        os.environ.get("WLR_BACKENDS") != "headless"
        or os.environ.get("SKY_TEST_SESSION") != "isolated"
    ):
        raise SystemExit("Use a disposable headless desktop")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get(
    "SKY_INSIGHT_TEST_DISPLAY"
):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use an isolated test desktop with private temporary files")

from archive import Archive, Policy
from main import GLib, Monitor
from recording import browse

app = Monitor()
entered = threading.Event()
resume = threading.Event()
errors = []
append = Archive.append
accepted = []
slow = "--slow" in sys.argv


def delayed_write(archive, point):
    accepted.append(point)
    entered.set()
    if not resume.wait(12):
        raise TimeoutError("GTK stopped processing events while closing")
    append(archive, point)


def steps(root):
    for _ in range(150):
        if app.window and app.timeline.points:
            break
        yield 50
    assert app.window and app.timeline.points
    app.open_page("record")
    app.record.root = root
    app.record.record(Policy(period=1))
    for _ in range(160):
        if entered.is_set() or app.record.recorder.failure:
            break
        yield 50
    writer = app.record.recorder
    assert entered.is_set() and writer.active, writer.status()
    assert not writer.written and len(accepted) == 1
    print("TEST close while first real sample awaits SQLite", flush=True)
    GLib.timeout_add(5200 if slow else 300, resume.set)
    app.quit_completely()
    if slow:
        # Exercise the former four-second cutoff and the actual slow-write UI.
        yield 4400
        assert app.window and app.writes.prompt and app.writes.prompt.get_mapped()
        assert writer.thread.is_alive() and not writer.active
        assert app.table.frame["sequence"] > accepted[0].seq
        print("PASS slow storage prompt visible, foreground sampler responsive", flush=True)


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - surface failures raised by GTK callbacks.
        errors.append(traceback.format_exc())
        app.quit()
    return GLib.SOURCE_REMOVE


with tempfile.TemporaryDirectory() as temp, patch.object(Archive, "append", delayed_write):
    folder = Path(temp)
    scenario = steps(folder)
    GLib.timeout_add(80, advance)
    code = app.run(["archive-close-test"])
    if errors:
        raise AssertionError(errors)
    recorder = app.record.recorder
    result = {
        "closed": app.window is None,
        "sampler_released": app.feed is None,
        "write_resumed": resume.is_set(),
        "writer_stopped": not recorder.thread.is_alive(),
        "written": recorder.written,
    }
    print("TEST at application return", result, flush=True)
    # Release the fixture after observing the outcome, even on a failing version.
    resume.set()
    recorder.thread.join(timeout=6)
    assert code == 0 and all(result.values()) and not recorder.failure, result
    page, stats = browse(folder)
    assert stats["count"] == 1 and page.points == tuple(accepted)
    print("PASS application waited for SQLite, sampler stopped, exact sample recovered", flush=True)
