"""Reject ambiguous process identities before dispatching frames to GTK."""

import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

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
