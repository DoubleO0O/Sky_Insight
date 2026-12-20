"""Navigate an isolated SQLite archive while rows expire or a read is in flight."""

import json
import os
import sys
import tempfile
import traceback
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

if "--installed" in sys.argv:
    if (
        os.environ.get("WLR_BACKENDS") != "headless"
        or os.environ.get("SKY_TEST_SESSION") != "isolated"
        or not Path("/dev/virtio-ports/sky.results").is_char_device()
    ):
        raise SystemExit("Use a disposable Wayland guest")
    sys.path.insert(0, "/usr/lib/sky-insight")
elif os.environ.get("DISPLAY") and os.environ["DISPLAY"] == os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
else:
    raise SystemExit("Use an isolated test display")

from archive import Policy, open_file
from history import Consumer, Timeline, digest
from main import GLib, Monitor
from model import size
from recording import browse


def wait(predicate):
    for _ in range(240):
        if predicate():
            return
        yield 40
    raise AssertionError((app.current_page, app.record.result.get_text()))


def steps(root):
    yield from wait(lambda: app.window and app.window.get_mapped() and app.table.frame)
    app.open_page("record")
    controls = app.record
    controls.root = root
    view = app.history_page
    midnight = int(datetime(2025, 1, 2).timestamp()) * 1000
    base = digest({
        "boot": "fixture", "sequence": 1, "elapsed_ms": 1000, "wall_ms": midnight,
        "window_ms": 1000, "cpu": {"busy": 92}, "processes": [],
    }, set())

    def point(index):
        return replace(base, seq=index, elapsed_ms=index * 1000,
                       wall_ms=midnight + (index - 4) * 1000 + 250, net_up=0)

    # Keep the live feed running. Use a fixed history for this synchronous UI
    # check so the next sampling tick cannot mask an outdated label.
    usage = controls.memory_usage
    yield from wait(usage.get_mapped)
    live = app.timeline
    binary = app.table.binary
    app.timeline = line = Timeline(minutes=60)
    try:
        task = Consumer(8, 14, "reader", 4.5, 2048, 10, 0, False)
        for index in range(1, 21):
            line.remember(replace(point(index), tasks=(task,)))
        controls.refresh()
        before = line.estimated_bytes
        assert size(before, binary) in usage.get_text()
        line.remember(point(1000))
        controls.refresh()
        assert line.estimated_bytes > before and line.task_count == 20
        assert "21 个采样点" in usage.get_text() and size(line.estimated_bytes, binary) in usage.get_text()
        controls.retention.set_selected(0)
        assert line.minutes == 15 and not line.task_count and line.estimated_bytes < before
        assert "已记录 1 个采样点" in usage.get_text(), usage.get_text()
        assert size(line.estimated_bytes, binary) in usage.get_text()
        app.format_checks["binary"].set_active(not binary)
        assert size(line.estimated_bytes, not binary) in usage.get_text()
        print("PASS history storage estimate tracks retained tasks, expiry and unit changes", flush=True)
    finally:
        app.timeline = live
        app.format_checks["binary"].set_active(binary)
        controls.refresh()
        view.show()

    with closing(open_file(root, Policy(period=1, span=5, circular=True), create=True)) as db:
        for index in range(1, 6):
            db.append(point(index))
        # Start with a short page. All button reads below use the normal size.
        controls.complete(db.page_with_stats(count=4), None)
        yield from wait(lambda: view.earlier.get_mapped())
        previous = view.archive
        assert previous.earlier and view.earlier.get_sensitive()
        view.choose_index(0)
        view.set_start()
        view.choose_index(1)
        view.set_end()
        view.choose_index(3)
        expected = [point(2), point(3)]
        note = view.range_note.get_text()
        assert "当前点 2025-01-02 00:00:01.250" in note
        assert "选区 2025-01-01 23:59:58.250 至 2025-01-01 23:59:59.250" in note
        assert "网络接收" in view.explanation.get_text() and "网络发送" not in view.explanation.get_text()
        for index in range(6, 13):
            db.append(point(index))
        view.earlier.emit("clicked")
        assert controls.loading and not view.latest.get_sensitive()
        yield from wait(lambda: not controls.loading)
        assert controls.page is None and not controls.delete.get_sensitive()
        assert view.archive is previous and view.selection() == expected
        assert view.archive_note.get_mapped() and "仍有采样" in view.archive_note.get_text()
        assert app.current_page == "history" and view.latest.get_sensitive()
        view.export()
        report = app.report_window
        report.format.set_selected(2)
        report.create.emit("clicked")
        yield from wait(lambda: report.rendered)
        assert report.archived and report.points == tuple(expected)
        assert "2025-01-01 23:59:59.250" in report.range.get_text()
        payload = json.loads(report.rendered[2]["preview"])
        assert [row["wall_ms"] for row in payload["samples"]] == [p.wall_ms for p in expected]
        saved = root / "expired-page.json"
        report.publish(saved)
        yield from wait(lambda: saved.exists() and not report.saving)
        assert json.loads(saved.read_bytes())["samples"] == payload["samples"]
        report.window.close()
        print("PASS expired archive cursor preserves the selected dates and exported rows", flush=True)

        with patch("record_view.browse", side_effect=PermissionError):
            view.latest.emit("clicked")
            yield from wait(lambda: not controls.loading)
        assert view.archive is previous and view.selection() == expected
        assert "无法访问" in view.archive_note.get_text()
        view.latest.emit("clicked")
        yield from wait(lambda: not controls.loading)
        assert not view.archive_note.get_visible() and view.points == [point(i) for i in range(8, 13)]
        controls.complete(db.page_with_stats(before=11), None)
        assert view.archive.later
        db.clear(db.page().proof)
        db.append(point(13))
        view.later.emit("clicked")
        yield from wait(lambda: not controls.loading)
        assert view.points[-1] == point(10) and "清除或更换" in view.archive_note.get_text()
        view.latest.emit("clicked")
        yield from wait(lambda: not controls.loading)
        assert view.points == [point(13)] and "编号 13" in view.archive_text.get_text()
        assert "共 1 点" in controls.result.get_text()
        db.clear(db.page().proof)
        view.latest.emit("clicked")
        yield from wait(lambda: not controls.loading)
        assert "尚无采样" in view.archive_note.get_text() and not controls.delete.get_sensitive()
        assert view.points == [point(13)] and view.archive is not None
        db.append(point(14))
        print("PASS a cleared library cannot reuse the old cursor or mislabel the row count", flush=True)

        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            if not release.wait(12):
                raise TimeoutError
            return browse(*args, **kwargs)

        with patch("record_view.browse", slow):
            view.latest.emit("clicked")
            try:
                yield from wait(entered.is_set)
                view.follow.emit("clicked")
                assert view.archive is None
            finally:
                release.set()
            yield from wait(lambda: not controls.loading)
        assert view.archive is None and app.current_page == "history"
        assert view.points and all(p.boot != base.boot for p in view.points)
        print("PASS a late page cannot override a return to live history", flush=True)

    app.open_page("record")
    controls.record(Policy(period=1))
    yield from wait(lambda: controls.recorder.written)
    controls.end()
    yield from wait(lambda: not controls.recorder.thread.is_alive())
    assert not controls.recorder.failure and controls.recorder.used > 0
    second = root / "other"
    second.mkdir(mode=0o700)
    chosen = SimpleNamespace(get_path=lambda: str(second))
    controls.folder(SimpleNamespace(select_folder_finish=lambda _: chosen), None)
    assert controls.root == second and controls.recorder is None
    assert not app.record_indicator.get_visible() and "文件" not in controls.status.get_text()
    assert not list(second.iterdir())
    print("PASS switching folders retires the stopped writer and its statistics", flush=True)
    app.quit_completely()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    return GLib.SOURCE_REMOVE


def failed(kind, error, trace):
    errors.append("".join(traceback.format_exception(kind, error, trace)))
    app.quit()


errors = []
with tempfile.TemporaryDirectory() as temporary:
    os.environ["XDG_CONFIG_HOME"] = temporary
    app = Monitor()
    scenario = steps(Path(temporary))
    with patch.object(sys, "excepthook", failed):
        GLib.timeout_add(80, advance)
        result = app.run(["sky-archive-navigation-test"])
    assert not errors, errors
    assert result == 0 and app.window is None and app.feed is None
