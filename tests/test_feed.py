"""Reject ambiguous process identities before dispatching frames to GTK."""

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from feed import Feed


def task(**changes):
    return {
        "pid": 11,
        "start": 30,
        "name": "worker",
        "uid": 1000,
        "threads": 1,
        "parent": 1,
        "nice": 0,
        "state": "S",
        "cpu": None,
        "rss": None,
        "virtual_bytes": 90000,
    } | changes


def frame(**changes):
    return {
        "schema": 1,
        "boot": "boot-id",
        "sequence": 1,
        "elapsed_ms": 1000,
        "wall_ms": 1700000000000,
        "ticks_per_second": 100,
        "window_ms": None,
        "window_cores": None,
        "scan_us": 1200,
        "engine_backlog": 0,
        "unreadable": 0,
        "dropped": 0,
        "processes": [task()],
        "cpu": None,
        "system": None,
        "memory": None,
        "cores": {},
    } | changes


def read(*messages):
    raw = b"".join(json.dumps(item).encode() + b"\n" for item in messages)
    return read_raw(raw)


def read_raw(raw):
    seen = []
    feed = Feed.__new__(Feed)
    feed.closed = False
    feed.child = SimpleNamespace(stdout=io.BytesIO(raw))
    feed.post = seen.append
    feed.read()
    return seen


class FeedTests(unittest.TestCase):
    def test_invalid_json_never_discloses_the_payload(self):
        for raw in (b'{"secret-name":', b"\xff", b"[" * 2000 + b"]" * 2000):
            with self.subTest(size=len(raw)):
                self.assertEqual(read_raw(raw), [{"error": "无法读取采样数据"}])

    def test_bad_envelopes_never_reach_the_ui(self):
        for item in (
            [],
            {"schema": 1},
            {"error": 3},
            frame(schema=True),
            frame(boot=" "),
            frame(sequence=0),
            frame(wall_ms=None),
            frame(wall_ms=2**64 - 1),
            frame(window_cores="four"),
            frame(system=1),
            frame(elapsed_ms=-1),
            frame(processes={}),
            frame(memory={"total": 0, "used": 0}),
            frame(cpu=[]),
        ):
            with self.subTest(item=item):
                self.assertEqual(read(item, frame()), [{"error": "无法读取采样数据"}])

    def test_ambiguous_or_incomplete_process_rows_invalidate_the_whole_sample(self):
        for rows in (
            [task(), task(start=50)],
            [task(), task()],
            [task(start=-1)],
            [task(pid=True)],
            [task(pid=0)],
            [task(uid=False)],
            [task(name=42)],
            [task(cpu=float("nan"))],
            [task(io_rates="unknown")],
            [task(scope=[])],
            [task(gallery={"pid": 10})],
            [task(), {"pid": 12, "start": 13}],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(read(frame(processes=rows)), [{"error": "无法读取采样数据"}])

    def test_older_or_cross_boot_samples_cannot_replace_a_live_selection(self):
        initial = frame()
        for newer in (frame(), frame(sequence=2, elapsed_ms=999), frame(sequence=2, boot="new")):
            with self.subTest(newer=newer):
                self.assertEqual(read(initial, newer), [initial, {"error": "无法读取采样数据"}])

    def test_gaps_and_pid_reuse_between_distinct_samples_are_valid(self):
        initial = frame(processes=[task(uid=None)])
        after = frame(sequence=8, elapsed_ms=2000, processes=[task(start=80)])
        error = {"error": "transient"}
        self.assertEqual(
            read(initial, error, after), [initial, error, after, {"error": "采集器已停止"}]
        )

    def test_schema_mismatch_remains_distinct_from_malformed_data(self):
        self.assertEqual(read(frame(schema=2)), [{"error": "采集器版本不匹配"}])


class FeedLifetimeTests(unittest.TestCase):
    """Simulate resource exhaustion without touching a real process or desktop."""

    def setUp(self):
        self.child = self.enterContext(patch("feed.subprocess.Popen")).return_value
        self.blocking = self.enterContext(patch("feed.os.set_blocking"))
        self.thread = self.enterContext(patch("feed.Thread"))
        self.idle = self.enterContext(patch("feed.GLib.idle_add"))
        self.callback = Mock()
        self.then = Mock()

    def assert_reaped(self):
        self.child.stdin.close.assert_called_once_with()
        self.child.wait.assert_called_once_with(timeout=0.4)
        self.child.kill.assert_not_called()
        self.child.stdout.close.assert_called_once_with()
        self.callback.assert_not_called()

    def test_pipe_setup_error_reaps_the_new_child_before_propagating(self):
        self.blocking.side_effect = OSError("nonblocking pipe unavailable")
        with self.assertRaisesRegex(OSError, "nonblocking pipe"):
            Feed(self.callback)
        self.thread.assert_not_called()
        self.assert_reaped()
        self.idle.assert_not_called()

    def test_reader_thread_start_failure_does_not_leave_an_emergency_engine(self):
        self.thread.return_value.start.side_effect = RuntimeError("no threads")
        with self.assertRaisesRegex(RuntimeError, "no threads"):
            Feed(self.callback, emergency=True)
        self.assert_reaped()
        self.idle.assert_not_called()

    def test_failed_reaper_start_still_schedules_one_main_loop_callback(self):
        feed = Feed(self.callback)
        self.thread.return_value.start.side_effect = RuntimeError("no threads")
        feed.close(then=self.then)
        feed.close(then=self.then)
        self.assert_reaped()
        self.then.assert_not_called()
        self.idle.assert_called_once_with(self.then, True)

    def test_late_start_error_cannot_reap_or_notify_twice(self):
        feed = Feed(self.callback)

        def started_before_error():
            feed.reap(self.then)
            raise RuntimeError("late failure")

        self.thread.return_value.start.side_effect = started_before_error
        feed.close(then=self.then)
        self.assert_reaped()
        self.idle.assert_called_once_with(self.then, True)

    def test_normal_close_leaves_the_wait_to_the_worker(self):
        feed = Feed(self.callback)
        feed.close(then=self.then)
        self.child.wait.assert_not_called()
        self.idle.assert_not_called()
        worker = self.thread.call_args.kwargs
        worker["target"](*worker["args"])
        self.assert_reaped()
        self.idle.assert_called_once_with(self.then, True)

    def test_reaper_allocation_failure_still_handles_a_stopped_child(self):
        feed = Feed(self.callback)
        self.thread.side_effect = MemoryError
        self.child.wait.side_effect = [subprocess.TimeoutExpired("engine", 0.4), -9]
        feed.close(then=self.then)
        self.child.kill.assert_called_once_with()
        self.assertEqual(self.child.wait.call_args_list, [call(timeout=0.4), call(timeout=1)])
        self.child.stdout.close.assert_called_once_with()
        self.idle.assert_called_once_with(self.then, True)

    def test_reap_timeout_never_claims_a_replacement_can_start(self):
        feed = Feed(self.callback)
        self.thread.return_value.start.side_effect = OSError("no threads")
        self.child.wait.side_effect = subprocess.TimeoutExpired("engine", 1)
        feed.close(then=self.then)
        self.child.kill.assert_called_once_with()
        self.idle.assert_called_once_with(self.then, False)

    def test_reap_error_never_loses_the_completion_callback(self):
        feed = Feed(self.callback)
        self.child.wait.side_effect = subprocess.TimeoutExpired("engine", 0.4)
        self.child.kill.side_effect = PermissionError
        feed.reap(self.then)
        self.idle.assert_called_once_with(self.then, False)
