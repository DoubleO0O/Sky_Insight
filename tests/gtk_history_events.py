"""Exercise event buttons on an isolated GTK display with known observations."""

import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

if "--installed" in sys.argv:
    if (
        os.environ.get("SKY_TEST_SESSION") != "isolated"
        or os.environ.get("WLR_BACKENDS") != "headless"
        or not Path("/dev/virtio-ports/sky.results").is_char_device()
    ):
        raise SystemExit("Use a disposable Wayland guest")
    directory = Path("/usr/lib/sky-insight")
elif (
    os.environ.get("DISPLAY")
    and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]
):
    directory = Path(__file__).resolve().parents[1] / "ui"
else:
    raise SystemExit("Use an isolated display")
sys.path.insert(0, str(directory))

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk
from history import Consumer, Timeline, digest
from model import stamp
from timeline_view import TimelineView


def settle():
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


def children(widget):
    child = widget.get_first_child()
    while child:
        yield child
        child = child.get_next_sibling()


def event_button(title):
    for row in list(children(page.events_box))[2:]:
        head = row.get_first_child()
        if head.get_first_child().get_text().startswith(title):
            return head.get_last_child()
    raise AssertionError(title)


def sample(index, **changes):
    return replace(
        base,
        seq=index,
        elapsed_ms=1000 * index,
        wall_ms=base.wall_ms + index * 1000,
        **changes,
    )


base = digest(
    {
        "boot": "isolated",
        "sequence": 0,
        "wall_ms": 1_750_000_000_000,
        "elapsed_ms": 0,
        "window_ms": 1000,
        "cpu": {"busy": 3.6},
        "processes": [],
    },
    set(),
)
mib = 1024**2
worker = Consumer(6, 12, "writer", 0.5, 5 * mib, 0, 51 * mib, False)
reader = Consumer(7, 10, "reader", 1.5, 12 * mib, 22 * mib, 0, False)
other = Consumer(4, 8, "other", 9.2, mib, 0, 2 * mib, False)
record = [
    sample(1),
    sample(2, tasks=(other, replace(worker, cpu=185))),
    sample(3, mem_psi=99.4, memory=27.3, tasks=(other, reader)),
    sample(4, disk_write=53.6 * mib, io_psi=2.7, tasks=(other, worker)),
    sample(5),
    sample(6, io_psi=15.3, tasks=(other, reader)),
    sample(7, gpu_temp=95, sensor_ms=base.wall_ms + 4900),
    sample(8),
]
app = SimpleNamespace(timeline=Timeline(), table=SimpleNamespace(live={}), dark=False)
for item in record:
    app.timeline.remember(item)
page = TimelineView(app)
window = Gtk.Window(child=page.widget, default_width=860, default_height=500)
window.present()
page.show()
settle()
scroll = page.body.get_ancestor(Gtk.ScrolledWindow).get_vadjustment()
try:
    for title, seq, name, value, process, amount in [
        ("磁盘活动", 6, "I/O 停顿", "15.3%", "reader", "22.0 MiB/s"),
        ("内存压力", 3, "内存停顿", "99.4%", "reader", "12.0 MiB"),
        ("单进程 CPU 峰值", 2, "进程 CPU 最高值", "185.0%", "writer", "185.0%"),
        ("温度偏高", 7, "最高 GPU 温度", "95.0 °C", None, None),
    ]:
        page.resume()
        page.lookup.set_text("other")
        page.find_task()
        page.resume()
        scroll.set_value(scroll.get_upper())
        settle()
        assert scroll.get_value() > 0
        event_button(title).emit("clicked")
        settle()
        assert page.selected == record[seq - 1].key == page.points[page.index].key
        actual = page.picker.get_selected_item().get_string()
        assert actual == name, (title, actual, name, page.readout.get_text())
        assert value in page.readout.get_text()
        assert not page.query and not page.lookup.get_text()
        assert scroll.get_value() == 0
        if process:
            first, unit = page.rankings[0]
            assert process in first.get_text() and "已退出" in first.get_text()
            assert unit.get_text() == amount
        else:
            assert stamp(record[seq - 1].sensor_ms) in page.readout.get_text()
        print("PASS", title, actual, value, process, amount)

    # A previous event of the same type has a different trigger. Stay in
    # the archive and keep the export selection intact when navigating.
    archive = SimpleNamespace(
        points=record[:5], first=1, last=5, earlier=False, later=True
    )
    page.use_archive(archive)
    page.set_end()
    event_button("磁盘活动").emit("clicked")
    settle()
    assert page.metric == "disk_write" and page.selected == record[3].key
    assert page.archive is archive and page.marks == [None, record[4].key]
    assert "53.6 MiB/s" in page.readout.get_text()
    assert page.rankings[0][1].get_text() == "51.0 MiB/s"
    print("PASS archived write peak retains archive and selection")
finally:
    window.destroy()
