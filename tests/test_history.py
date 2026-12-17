import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import Timeline, aggregate, describe, digest, segments, select_peak


def sample(seq, cpu=3.0, start=1, boot="demo", offset=0, stamp=None):
    return {"schema": 1, "boot": boot, "sequence": seq,
            "wall_ms": 1_750_000_000_000 + seq * 1000 + offset, "elapsed_ms": seq * 1000 if stamp is None else stamp,
            "window_ms": 1000, "cpu": {"busy": cpu}, "memory": {"total": 10_000, "used": 8300},
            "system": {"pressure": {"cpu": {"stalled": 3.4}}, "interfaces": {}, "disks": {}},
            "processes": [{"name": "editor", "start": start, "pid": 8, "cpu": cpu, "rss": 1000}]}


class HistoryTests(unittest.TestCase):
    def test_unbalanced_cpu_window_is_local_to_one_metric(self):
        line = Timeline()
        line.append(sample(1, 7))
        frame = sample(2, 82)
        frame["cpu"] = {"busy": None, "iowait": None, "elapsed_ticks": 274, "expected_ticks": 400.0}
        point = line.append(frame)
        line.append(sample(3, 0))
        self.assertIsNone(point.cpu)
        self.assertIsNone(point.gap)
        self.assertEqual(point.tasks[0].cpu, 82)
        self.assertEqual(point.memory, 83)
        self.assertIn("274", point.cpu_warning)
        self.assertIn("400", point.cpu_warning)
        self.assertEqual(select_peak(line.points, "cpu").seq, 1)
        self.assertEqual([p.cpu for p in aggregate(line.points, 1, "cpu")], [7, None, 0])
        self.assertFalse(line.points[-1].cpu_warning)

    def test_ring_has_an_absolute_limit_even_with_duplicate_timestamps(self):
        line = Timeline(capacity=12)
        for i in range(30):
            line.append(sample(i, stamp=1000))
        self.assertEqual(len(line.points), 12)

    def test_retention_can_be_shortened_without_waiting_for_more_samples(self):
        line = Timeline(minutes=60)
        for i in (0, 901, 1400):
            line.append(sample(i))
        line.set_minutes(15)
        self.assertEqual([p.seq for p in line.points], [901, 1400])

    def test_gap_breaks_line_and_event_counts(self):
        line = Timeline()
        for i in (2, 3, 5, 6):
            line.append(sample(i, 95))
        self.assertEqual(len(segments(line.points)), 2)
        self.assertIn("丢样", line.points[2].gap)

    def test_clock_jump_and_new_boot_preserve_both_sides(self):
        line = Timeline()
        line.append(sample(2))
        line.append(sample(3, offset=-120_000))
        self.assertIn("时钟", line.points[-1].gap)
        line.append(sample(1, boot="new"))
        self.assertIn("启动", line.points[-1].gap)

    def test_peak_selects_the_exact_occurrence(self):
        line = Timeline()
        for i, cpu in enumerate((4, 92, 7, 5)):
            line.append(sample(i, cpu))
        self.assertEqual(select_peak(line.points, "cpu").seq, 1)
        self.assertEqual(aggregate(line.points, 1, "cpu")[0].seq, 1)

    def test_late_peak_cannot_erase_a_break_when_zoomed_out(self):
        line = Timeline()
        for seq, value in ((1, 4), (2, 12), (4, 5), (5, 91), (6, 2)):
            line.append(sample(seq, value))
        drawn = aggregate(line.points, 1, "cpu")
        self.assertEqual(len(segments(drawn)), 2)
        self.assertEqual(select_peak(drawn, "cpu").seq, 5)
        self.assertEqual(drawn[-1].wall_ms, line.points[3].wall_ms)

    def test_suspend_marker_has_priority_over_the_generic_delay(self):
        line = Timeline(minutes=30)
        line.append(sample(1))
        first = line.append(dict(sample(2, offset=60000, stamp=62000),
                                 suspended_ms=60000, window_ms=None))
        self.assertIn("休眠", first.gap)
        self.assertIsNone(line.append(sample(3, offset=60000, stamp=63000)).gap)

    def test_retention_evicts_gap_counts_and_never_joins_clock_reversals(self):
        line = Timeline(capacity=2)
        line.append(sample(1))
        self.assertTrue(line.append(sample(2, stamp=850)).gap)
        line.append(sample(3, stamp=1850))
        line.append(sample(4, stamp=2850))
        self.assertEqual(line.gaps, 0)

    def test_missing_is_not_zero_and_is_not_a_peak(self):
        line = Timeline()
        line.append(sample(1, None))
        self.assertIsNone(select_peak(line.points, "cpu"))
        self.assertIsNone(line.points[-1].disk_read)

    def test_exit_and_pid_reuse_are_distinct_in_history(self):
        line = Timeline()
        line.append(sample(1, 91.2))
        line.append(sample(2, 0, start=2))
        p = line.points[0]
        self.assertNotEqual(p.tasks[0].key(p.boot), line.points[-1].tasks[0].key(p.boot))
        self.assertIn("CPU", describe(p))

    def test_no_unbounded_process_history(self):
        frame = sample(2)
        frame["processes"] = [dict(frame["processes"][0], pid=p, cpu=p, rss=160-p) for p in range(1, 141)]
        point = digest(frame, {("demo", 65, 1)}, top=4)
        self.assertIn(65, [p.pid for p in point.tasks])
        self.assertLessEqual(len(point.tasks), 4 * 3 + 1)
