import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from health import SamplingCounters, validate
from history import Timeline
from test_history import sample


class SamplingCountersTests(unittest.TestCase):
    def test_backpressure_peaks_and_drop_counters_survive_an_empty_queue(self):
        history = Timeline()
        feed = SimpleNamespace(dropped=2)
        first = sample(1)
        first.update(scan_us=70, dropped=3, engine_backlog=1, view_backlog=1)
        stats = SamplingCounters()
        history.append(first)
        stats.observe(first, history, feed, now=1024)
        second = sample(3)
        second.update(scan_us=56, dropped=3, engine_backlog=0, view_backlog=0)
        history.append(second)
        data = stats.observe(second, history, feed, now=3005)
        self.assertEqual(data["latency_ms"], 5)
        self.assertEqual(data["peak_latency_ms"], 24)
        self.assertEqual(data["engine_backlog"], 0)
        self.assertEqual(data["view_backlog"], 0)
        self.assertEqual(data["peak_engine_backlog"], 1)
        self.assertEqual(data["peak_view_backlog"], 1)
        self.assertEqual(data["engine_dropped"] + data["view_dropped"], 5)
        self.assertEqual(data["gaps"], 1)
        self.assertEqual(data["history_tasks"], 2)
        self.assertTrue(validate(data))

    def test_private_fields_never_become_status_values(self):
        f = sample(7)
        f.update(notes="not for the bus", uid=5726, wall_ms=1234567890)
        line = Timeline()
        line.append(f)
        stats = SamplingCounters()
        data = stats.observe(f, line, SimpleNamespace(dropped=0), now=7012)
        self.assertTrue(all(type(n) is int and n >= 0 for n in data.values()))
        self.assertFalse(
            {"wall_ms", "uid", "boot", "pid", "tasks", "notes"} & data.keys()
        )
        self.assertFalse(validate(dict(data, pid=7)))
        self.assertFalse(validate(dict(data, view_dropped=-1)))
        self.assertFalse(validate(dict(data, version=True)))
        self.assertFalse(validate(dict(data, version=15)))
        self.assertFalse(validate({}))
        self.assertFalse(validate(["invalid"]))

    def test_elapsed_and_retained_counts_are_separate(self):
        history = Timeline(capacity=3)
        stats = SamplingCounters()
        for seq in range(8):
            frame = sample(seq)
            history.append(frame)
            data = stats.observe(
                frame, history, SimpleNamespace(dropped=0), now=seq * 1000
            )
        self.assertEqual(data["delivered"], 8)
        self.assertEqual(data["history_points"], 3)
        self.assertEqual(data["point_limit"], 3)
        self.assertEqual(data["period_ms"], 1000)
