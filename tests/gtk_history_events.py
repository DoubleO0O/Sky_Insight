"""Exercise event buttons on an isolated GTK display with known observations."""

import json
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

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk
from history import Consumer, Timeline, digest
from main import Monitor
from model import stamp
from overview import Overview
from report import Report
from screen import Tile
from timeline_view import CHARTS


def settle():
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


def report_ready(panel):
    deadline = time.monotonic() + 5
    while panel.rendered is None and time.monotonic() < deadline:
        settle()
    assert panel.rendered and panel.save.get_sensitive(), panel.status.get_text()
    return panel.rendered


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
app = Monitor()
app.timeline = Timeline()
app.samples_current = lambda: True
app.current_page = "history"
options = app.options()
app.table.accept({"boot": "isolated", "sequence": 1, "processes": []})
for item in record:
    app.timeline.remember(item)
page = app.history_page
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

    # Busy time rises but never crosses its threshold. The waiting spike
    # belongs to the first point, as does the corresponding process list.
    waiting = [
        sample(1, cpu=40, cpu_psi=70, tasks=(worker,)),
        sample(2, cpu=60, cpu_psi=12, tasks=(other,)),
    ]
    page.use_archive(
        SimpleNamespace(points=waiting, first=1, last=2, earlier=False, later=False)
    )
    event_button("CPU 繁忙").emit("clicked")
    settle()
    assert page.selected == waiting[0].key == page.points[page.index].key
    assert page.metric == "cpu_psi" and "70.0%" in page.readout.get_text()
    assert "writer" in page.rankings[0][0].get_text()
    print("PASS subthreshold busy time cannot move the CPU wait peak")

    frame = {
        "boot": "isolated",
        "sequence": 1,
        "wall_ms": base.wall_ms,
        "elapsed_ms": 1000,
        "window_ms": 1000,
        "processes": [
            {
                "pid": i,
                "start": i,
                "name": "busy-reader",
                "cpu": 5,
                "rss": 12 * mib,
                "io_rates": {"read": 50 * mib, "write": 0},
            }
            for i in range(1, 6)
        ],
    }
    frame["processes"].append(
        {
            "pid": 6,
            "start": 55,
            "name": "quiet-writer",
            "cpu": 0,
            "rss": mib,
            "io_rates": {"read": 0, "write": 40 * mib},
        }
    )
    mixed = replace(digest(frame, set()), disk_write=40 * mib)
    page.use_archive(
        SimpleNamespace(points=[mixed], first=1, last=1, earlier=False, later=False)
    )
    event_button("磁盘活动").emit("clicked")
    settle()
    assert page.metric == "disk_write"
    assert "quiet-writer" in page.rankings[0][0].get_text()
    assert page.rankings[0][1].get_text() == "40.0 MiB/s"
    print("PASS write leader remains visible alongside five heavier readers")

    # Keep a read-only page open while a frozen process list still shows
    # the old PID. Only the fresh sample knows which instance is present.
    app.table.accept(frame)
    app.table.freeze(True)
    page.show()
    first = page.rankings[0][0]
    assert "已退出" not in first.get_text()
    original = page.selected, page.readout.get_text(), page.rankings[0][1].get_text()
    replacement = dict(frame["processes"][-1], start=56)
    app.table.accept(dict(frame, sequence=2, processes=[replacement]))
    page.refresh_presence()
    assert "已退出" in first.get_text() and "已退出" in first.get_tooltip_text()
    assert ("isolated", 6, 55) in app.table.live
    app.samples_current = lambda: False
    page.refresh_presence()
    assert "状态未知" in first.get_text() and "已退出" not in first.get_text()
    assert original == (
        page.selected,
        page.readout.get_text(),
        page.rankings[0][1].get_text(),
    )
    app.samples_current = lambda: True
    app.table.freeze(False)
    print("PASS frozen table and stale feed cannot mislabel recorded processes")

    # A live sample can arrive between Tab and Space, or while GTK is
    # animating activation. Only the same event may keep the focused button.
    app.timeline = Timeline()
    app.timeline.remember(sample(1, disk_write=44 * mib, tasks=(worker,)))
    page.use_archive(None)
    settle()
    focused = event_button("磁盘活动")
    assert focused.grab_focus()
    settle()
    assert window.get_focus() is focused
    app.timeline.remember(sample(2, disk_write=63 * mib, tasks=(worker,)))
    page.show()
    settle()
    assert window.get_focus() is focused, "a new sample stole keyboard focus"
    assert event_button("磁盘活动") is focused
    readout = focused.get_parent().get_next_sibling()
    assert "63.0 MiB/s" in readout.get_text()
    app.timeline.remember(sample(3, cpu=96.0))
    page.show()
    settle()
    assert window.get_focus() is focused and event_button("磁盘活动") is focused
    assert focused.activate()
    settle()
    settle()
    assert page.selected == sample(2).key and page.metric == "disk_write"
    assert "63.0 MiB/s" in page.readout.get_text() and window.get_focus() is page.cursor
    print("PASS live event retains focus and opens its updated peak")

    page.resume()
    assert focused.grab_focus()
    for n in range(4, 16):
        app.timeline.remember(sample(n, memory=97.0 if n % 2 == 0 else 20.0))
        page.show()
    settle()
    assert focused.get_root() is None
    assert len(list(children(page.events_box))) == 7
    earlier = page.events_box.get_first_child().get_last_child()
    assert earlier.get_label() == "更早的事件" and window.get_focus() is earlier
    focused.emit("clicked")
    assert page.selected is None, "a retired button navigated to an unrelated point"
    earlier.emit("clicked")
    settle()
    assert page.selected == sample(4).key
    print("PASS evicted event cannot redirect a late activation")

    # The same interval can also appear in a long-term recording, where
    # the task metadata can differ from the in-memory sample.
    app.timeline = Timeline()
    app.timeline.remember(sample(1, disk_write=54 * mib, tasks=(worker,)))
    page.use_archive(None)
    live_button = event_button("磁盘活动")
    assert "writer" in live_button.get_parent().get_parent().get_last_child().get_text()
    archived = sample(1, disk_write=54 * mib, tasks=(replace(worker, name="recorded"),))
    page.use_archive(
        SimpleNamespace(points=[archived], first=1, last=1, earlier=False, later=False)
    )
    settle()
    archived_button = event_button("磁盘活动")
    caption = archived_button.get_parent().get_parent().get_last_child().get_text()
    assert "recorded" in caption and "writer" not in caption, caption
    live_button.emit("clicked")
    assert page.selected is None
    print("PASS switching sources separates identical event timestamps")

    # The report window is non-modal. A second explicit export must use
    # the visible range, even when its timestamps also occur in memory.
    page.use_archive(None)
    page.export()
    panel = app.report_window
    try:
        panel.format.set_selected(2)
        panel.subject.set_selected(1)
        panel.duration.set_selected(1)
        panel.create.emit("clicked")
        live = report_ready(panel)
        assert live[0].include_members and live[0].points[0].disk_write == 54 * mib
        page.export()
        assert panel.rendered is live
        saved = replace(archived, disk_write=17 * mib, tasks=(reader,))
        page.use_archive(SimpleNamespace(points=[saved], first=1, last=1, earlier=False, later=False))
        assert panel.rendered is live, "navigation by itself must not replace an approved preview"
        page.export()
        assert not panel.save.get_sensitive() and panel.rendered is None
        doc, kind, output = report_ready(panel)
        assert kind == "json" and doc.points == (saved,) and not doc.include_members
        assert "长期记录" in panel.range.get_text()
        assert panel.duration.get_selected() == panel.subject.get_selected() == 0
        assert panel.keys == [{}, {"task": reader.key(saved.boot)}]
        assert json.loads(output["preview"])["samples"][0]["values"]["disk_write"] == 17 * mib
        page.use_archive(
            SimpleNamespace(points=[saved, sample(2)], first=1, last=2, earlier=False, later=False)
        )
        page.export()
        old_job = panel.pending
        page.choose_index(1)
        page.set_start()
        page.export()
        assert panel.pending is not old_job
        assert report_ready(panel)[0].points == (sample(2),)
        page.use_archive(None)
        page.export()
        assert report_ready(panel)[0].points[0].disk_write == 54 * mib
        assert "内存记录" in panel.range.get_text()
        print("PASS re-export replaces the frozen range, source and subject only on request")
    finally:
        panel.window.close()

    # Render the real plot at ten samples per pixel. A maximum-only
    # reducer paints a solid line at 100% even though every other sample is idle.
    alternating = [sample(i, cpu=0 if i % 2 else 100) for i in range(1200)]
    page.use_archive(SimpleNamespace(points=alternating, first=1, last=1200, earlier=False, later=False))
    page.picker.set_selected(0)
    plot = cairo.ImageSurface(cairo.FORMAT_A8, 120, 96)
    page.draw(page.chart, cairo.Context(plot), 120, 96)
    plot.flush()
    pixels = bytes(plot.get_data())
    for y in (6, 48, 89):
        offset = y * plot.get_stride()
        assert sum(v > 150 for v in pixels[offset + 10:offset + 110]) >= 90, y
    assert len(page.selection()) == 1200
    print("PASS dense CPU plot retains idle troughs and peaks without reducing exported samples")

    # The only peak label must agree with both the locator and exported range.
    selected = [sample(i, cpu=v) for i, v in enumerate([99, 10, 20, None, None])]
    page.use_archive(SimpleNamespace(points=selected, first=1, last=5, earlier=False, later=False))
    page.picker.set_selected(0)
    page.choose_index(1)
    page.set_start()
    page.choose_index(2)
    page.set_end()
    page.peak()
    assert page.selected == selected[2].key
    raw = json.loads(b"".join(Report(page.selection(), ("cpu",)).chunks("json")))
    assert [item["values"]["cpu"] for item in raw["samples"]] == [10, 20]
    assert "选区峰值 20.0%" in page.limit.get_text(), page.limit.get_text()
    assert stamp(selected[2].wall_ms) in page.limit.get_text()
    page.choose_index(3)
    page.set_start()
    page.choose_index(4)
    page.set_end()
    page.peak()
    assert "没有" in page.range_note.get_text() and "99.0%" not in page.limit.get_text()
    assert "选区" in page.limit.get_text() and "没有" in page.limit.get_text()
    page.archive.points = selected[:3]
    page.show()
    assert not page.selection() and "超出" in page.limit.get_text()
    page.clear_selection()
    assert "本页峰值 99.0%" in page.limit.get_text()
    print("PASS peak label, navigation and export agree for selected, missing and expired ranges")

    # Zoom away from a marked interval, then jump back to its actual peak.
    long_page = [sample(i, cpu=70 if i == 2 else 20) for i in range(100)]
    page.use_archive(
        SimpleNamespace(points=long_page, first=1, last=100, earlier=False, later=False)
    )
    page.picker.set_selected(0)
    page.choose_index(4)
    page.set_start()
    page.choose_index(0)
    page.set_end()
    page.choose_index(99)
    page.zoom(2)
    settle()
    assert page.drawing == long_page[-25:]
    assert "选区峰值 70.0%" in page.limit.get_text()
    assert stamp(long_page[2].wall_ms) in page.limit.get_text()
    assert page.selection() == long_page[:5] and "共 5 个采样点" in page.range_note.get_text()
    page.peak()
    assert page.selected == long_page[2].key and page.selection() == long_page[:5]
    assert page.drawing == long_page[:25]
    print("PASS zoom leaves the reversed export interval and its peak intact")

    # Toggle the actual display controls while the archive is idle. There
    # is no incoming sample to trigger a redraw or rebuild the event list.
    pinned = sample(
        1, memory=97, net_down=1_000_000, net_up=2_000_000, swap_out=3_000_000,
        disk_write=40_000_000, disk_read=0,
        tasks=(replace(worker, rss=1_000_000_000, write=40_000_000),),
    )
    archive = SimpleNamespace(points=[pinned], first=1, last=1, earlier=False, later=False)
    page.use_archive(archive)
    page.choose_index(0)
    page.set_end()
    page.picker.set_selected(tuple(CHARTS).index("net_down"))
    assert "976.6 KiB/s" in page.readout.get_text()
    memory_row = page.event_rows["内存压力", pinned.key]
    write_row = page.event_rows["磁盘活动", pinned.key]
    assert "953.7 MiB" in memory_row.info.get_text()
    app.format_checks["bits"].set_active(True)
    assert "8.0 Mbit/s" in page.readout.get_text() and "8.0 Mbit/s" in page.limit.get_text()
    page.picker.set_selected(tuple(CHARTS).index("net_up"))
    assert "16.0 Mbit/s" in page.readout.get_text()
    page.picker.set_selected(tuple(CHARTS).index("disk_write"))
    assert "38.1 MiB/s" in page.readout.get_text()
    app.format_checks["binary"].set_active(False)
    assert "40.0 MB/s" in page.readout.get_text() and "40.0 MB/s" in page.limit.get_text()
    assert page.rankings[0][1].get_text() == "40.0 MB/s"
    assert "40.0 MB/s" in write_row.reading.get_text() and "40.0 MB/s" in write_row.info.get_text()
    assert "3.0 MB/s" in page.findings.get_text() and "3.0 MB/s" in memory_row.reading.get_text()
    assert "1.0 GB" in memory_row.info.get_text()
    exported = Report(page.selection(), ("net_down", "disk_write", "memory"), task=worker.key(pinned.boot))
    raw = json.loads(b"".join(exported.chunks("json")))
    assert raw["metrics"]["net_down"]["unit"] == "B/s"
    assert raw["samples"][0]["values"]["net_down"] == 1_000_000
    assert raw["samples"][0]["members"][0]["values"]["rss"] == 1_000_000_000
    memory_row.button.emit("clicked")
    assert page.metric == "swap_out" and "3.0 MB/s" in page.readout.get_text()
    assert page.rankings[0][1].get_text() == "1.0 GB"
    app.format_checks["binary"].set_active(True)
    assert page.rankings[0][1].get_text() == "953.7 MiB"
    assert "953.7 MiB" in memory_row.info.get_text()
    page.picker.set_selected(tuple(CHARTS).index("net_down"))
    app.format_checks["bits"].set_active(False)
    assert "976.6 KiB/s" in page.limit.get_text()
    assert page.archive is archive and page.selected == pinned.key
    assert page.marks == [None, pinned.key] and page.selection() == [pinned]
    assert pinned.net_down == 1_000_000 and pinned.tasks[0].rss == 1_000_000_000
    print("PASS unit switches refresh archive values, leaders and event cards in place")

    # A device or pressure reading can have a different unit and denominator
    # from its accompanying process ranking. A search must preserve both.
    workers = tuple(replace(worker, pid=100 + i, cpu=132.7 - i) for i in range(7))
    matched = sample(4, gpu=97, sensor_ms=base.wall_ms + 4000, tasks=workers)
    page.use_archive(SimpleNamespace(points=[matched], first=1, last=1, earlier=False, later=False))
    page.picker.set_selected(tuple(CHARTS).index("gpu"))
    page.lookup.set_text("writer")
    page.find_task()
    assert "97.0%" in page.readout.get_text() and page.rankings[0][1].get_text() == "132.7%"
    for metric, heading in [
        ("gpu", "同期进程 CPU 排行（单核 100%）"),
        ("net_up", "同期进程 CPU 排行（单核 100%）"),
        ("cpu_psi", "同期进程 CPU 排行（单核 100%）"),
        ("memory", "同期进程 RSS 排行"),
        ("disk_read", "同期读取排行"),
        ("disk_write", "同期写入排行"),
        ("io_psi", "同期读写合计排行"),
    ]:
        page.picker.set_selected(tuple(CHARTS).index(metric))
        assert page.tasks_title.get_text() == heading, (metric, page.tasks_title.get_text())
        assert page.match_note.get_visible() and "匹配 7 项" in page.match_note.get_text()
        assert "前 5" in page.match_note.get_text()
    for token, count in [("105", 1), ("absent", 0)]:
        page.lookup.set_text(token)
        page.find_task()
        assert page.match_note.get_text() == f"此时匹配 {count} 项"
        assert len(page.ranked_tasks) == count
    page.lookup.set_text("")
    page.find_task()
    assert not page.match_note.get_visible() and not page.match_note.get_text()
    print("PASS filtering preserves ranking units and identifies truncated results")

    app.timeline = Timeline()
    page.use_archive(None)
    settle()
    assert not page.foot.get_text() and not page.follow.get_sensitive()
    assert not page.readout.get_text() and not page.cursor.get_sensitive()
    assert len(list(children(page.events_box))) == 2
    assert "未记录" in page.range_note.get_text()
    print("PASS empty history clears counts, controls and old actions")

    app.bits, app.stream_error, app.last_sample = False, None, 1
    for item in (
        sample(1, cpu=25, disk_write=100),
        sample(3, cpu=0, disk_write=400, gap="采样中断"),
        sample(4, cpu=None, disk_write=None),
    ):
        app.timeline.remember(item)
    overview = Overview(app)
    overview.show()
    board = SimpleNamespace(controller=SimpleNamespace(app=app), mini=True, editable=False)
    tile = Tile(board, 0, {"metric": "cpu", "view": "graph", "colour": "#008800"})
    tile.update(list(app.timeline.points))
    assert overview.cards["disk_write"].series == [25, 100, None]
    assert tile.series == overview.cards["cpu"].series == [25, 0, None]
    assert tile.breaks == overview.cards["cpu"].breaks == {1}
    print("PASS overview and monitor tile retain the first value after a gap")

    app.timeline.remember(replace(pinned, seq=5))
    app.overview = overview
    app.current_page = "overview"
    app.format_checks["bits"].set_active(True)
    app.format_checks["binary"].set_active(False)
    assert overview.cards["net_down"].value.get_text() == "8.0 Mbit/s"
    assert overview.cards["disk_write"].value.get_text() == "40.0 MB/s"
    assert "40.0 MB/s" in overview.alert.get_text()
    network = Tile(board, 0, {"metric": "net_down", "view": "number", "colour": "#008800"})
    network.update([pinned])
    assert network.number.get_text() == "8.0 Mbit/s"
    print("PASS overview, monitor tile and archive share units while JSON uses byte values")
finally:
    window.destroy()
