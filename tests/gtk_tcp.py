"""Exercise the opt-in measurement on a test-owned loopback connection."""

import os
import subprocess
import sys
import traceback
from pathlib import Path

installed = "--installed" in sys.argv
if installed:
    if (
        not Path("/dev/virtio-ports/sky.results").exists()
        or os.environ.get("WLR_BACKENDS") != "headless"
        or os.environ.get("SKY_TEST_SESSION") != "isolated"
    ):
        raise SystemExit("Use the disposable Wayland test guest")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("A dedicated test display is required")

from main import GLib, Gtk, Monitor
from test_tcp_usage import local_pair

app = Monitor()
errors = []


def wait(predicate):
    for _ in range(160):
        if predicate():
            return
        yield 50
    panel = app.inspector
    raise AssertionError((panel.status.get_text(), panel.usage.get_text()) if panel else "No panel")


def answer(panel, accept):
    yield from wait(lambda: panel.consent is not None)
    yield 350
    if installed:
        keys = ["-k", "Tab", "-s", "120", "-k", "Return"] if accept else ["-k", "Escape"]
        proc = subprocess.Popen(["wtype", "-s", "230", *keys, "-s", "120"])
        yield from wait(lambda: proc.poll() is not None)
        assert proc.returncode == 0
    else:
        dialogs = [w for w in Gtk.Window.list_toplevels() if w.get_transient_for() is panel.window]
        assert len(dialogs) == 1
        widgets = [dialogs[0]]
        button = None
        while widgets:
            item = widgets.pop()
            if isinstance(item, Gtk.Button) and item.get_label() == ("允许本次测量" if accept else "取消"):
                button = item
                break
            child = item.get_first_child()
            while child is not None:
                widgets.append(child)
                child = child.get_next_sibling()
        assert button and button.get_sensitive()
        button.emit("clicked")
    yield from wait(lambda: panel.consent is None)


def steps(client, peer):
    yield from wait(lambda: app.window and app.table.latest and app.window.get_mapped())
    app.focus_search()
    app.search.set_text(f"pid:{os.getpid()}")
    app.pick_first()
    yield from wait(lambda: app.inspect.get_sensitive())
    app.inspect_selected()
    panel = app.inspector
    assert not panel.measure.get_visible()
    panel.tab_picker.set_selected(3)
    yield from wait(lambda: panel.reader.cancel is None and panel.items.items)
    assert panel.measure.get_visible() and not panel.measure.get_sensitive()
    index = next(i for i, row in enumerate(panel.items.items) if client.fileno() in row["fds"])
    panel.items.selection.set_selected(index)
    assert panel.measure.get_sensitive() and not panel.usage.get_visible()
    panel.measure.emit("clicked")
    yield from answer(panel, False)
    assert panel.traffic.cancel is None and not panel.usage.get_visible()
    print("PASS opt-in only, cancelled measurement left no result")
    before = app.table.latest["sequence"]
    panel.measure.emit("clicked")
    yield from answer(panel, True)
    yield from wait(lambda: panel.traffic.cancel is not None)
    yield 240
    client.sendall(b"x" * 8192)
    peer.sendall(b"y" * 4096)
    yield from wait(lambda: panel.traffic.cancel is None)
    text = panel.usage.get_text()
    print("measurement", text, flush=True)
    assert "4.0 KiB" in text and "8.0 KiB" in text and "分摊未知" in text
    assert "127.0.0.1" not in text and app.table.latest["sequence"] > before
    assert panel.measure.get_sensitive()
    if installed:
        subprocess.run(["grim", "measured-local-tcp.png"], timeout=4, check=True)
    panel.measure.emit("clicked")
    yield from answer(panel, True)
    yield from wait(lambda: panel.traffic.cancel is not None)
    panel.tab_picker.set_selected(0)
    yield 1300
    assert not panel.usage.get_visible() and not panel.usage.get_text() and panel.traffic.cancel is None
    print("PASS exact loopback totals while sampling, navigation cancels and removes readings")
    panel.window.close()
    app.window.close()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - report GTK callback failures to the test process.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return GLib.SOURCE_REMOVE


with local_pair() as pair:
    GLib.timeout_add(80, advance, steps(*pair))
    status = app.run(["test-measurement"])
if errors:
    raise AssertionError(errors)
assert status == 0 and app.feed is None
