import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import Timeline, aggregate, describe, digest, segments, select_peak


def sample(seq, cpu=3.0, start=1, boot="demo", offset=0, stamp=None):
    return {"schema": 1, "boot": boot, "sequence": seq,
            "wall_ms": 1_750_000_000_000 + seq * 1000 + offset, "elapsed_ms": seq * 1000 if stamp is None else stamp,
            "window_ms": 1000, "cpu": {"busy": cpu}, "memory": {"total": 10_000, "used": 8300},
            "system": {"pressure": {"cpu": {"stalled": 3.4}}, "interfaces": {}, "disks": {}},
            "processes": [{"name": "editor", "start": start, "pid": 8, "cpu": cpu, "rss": 1000}]}


class HistoryTests(unittest.TestCase):
    def test_empty_process_frame_keeps_the_cost_of_retained_tasks(self):
        line = Timeline()
        for i in range(30):
            frame = sample(i)
            frame["processes"][0]["name"] = "图像处理" * 22
            line.append(frame)
        before = line.estimated_bytes
        line.append({**sample(30), "processes": []})
        self.assertEqual(line.task_count, 30)
        self.assertGreater(line.estimated_bytes, before)

    def test_one_long_label_is_charged_only_to_its_own_sample(self):
        first, last, plain = Timeline(), Timeline(), Timeline()
        for i in range(12):
            frame = sample(i)
            wide = {**frame, "processes": [{**frame["processes"][0], "name": "解码器" * 30}]}
            first.append(wide if i == 0 else frame)
            last.append(wide if i == 11 else frame)
            plain.append(frame)
        self.assertGreater(first.estimated_bytes, plain.estimated_bytes)
        self.assertEqual(first.estimated_bytes, last.estimated_bytes)

    def test_estimate_drops_expired_data_and_resets_on_clear(self):
        line = Timeline(minutes=60, capacity=4)
        empty = line.estimated_bytes

        def check_contents():
            rebuilt = Timeline(minutes=line.minutes, capacity=4)
            for point in line.points:
                rebuilt.remember(point)
            self.assertEqual(line.estimated_bytes, rebuilt.estimated_bytes)

        for i in (0, 100, 200, 950, 951):
            frame = sample(i)
            frame["processes"][0]["name"] = "任务" * (1 + i % 37)
            line.append(frame)
        self.assertEqual([p.seq for p in line.points], [100, 200, 950, 951])
        check_contents()
        line.append(sample(1101))
        line.set_minutes(15)
        self.assertEqual([p.seq for p in line.points], [950, 951, 1101])
        check_contents()
        with patch("history.TASK_LIMIT", 2):
            line.append(sample(1102))
            self.assertEqual(line.task_count, 2)
            check_contents()
        line.clear()
        self.assertEqual(line.estimated_bytes, empty)
        line.append(sample(1))
        check_contents()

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
        drawn = aggregate(line.points, 1, "cpu")
        self.assertIs(select_peak(drawn, "cpu"), line.points[1])
        self.assertIs(drawn[0], line.points[0])

    def test_zoomed_chart_preserves_idle_troughs_and_the_final_point(self):
        line = Timeline()
        for seq in range(16):
            line.append(sample(seq, 100 if seq % 2 == 0 else 0))
        drawn = aggregate(line.points, 4, "cpu")
        self.assertEqual([p.cpu for p in drawn].count(0), 8)
        self.assertIs(drawn[-1], line.points[-1])

    def test_dense_chart_keeps_first_min_max_last_and_the_exact_cursor_sample(self):
        line = Timeline()
        for seq, cpu in enumerate((40, 42, 12, 99, 91, 22, 19, 32, 60, 63, 86, 34, 76, 0, 25, 59)):
            line.append(sample(seq, cpu))
        points = list(line.points)
        drawn = aggregate(points, 2, "cpu", focus=points[5])
        self.assertEqual([p.seq for p in drawn], [0, 2, 3, 5, 7, 8, 10, 13, 15])
        self.assertIs(select_peak(drawn, "cpu"), points[3])
        self.assertIs(drawn[3], points[5])

    def test_dense_chart_preserves_both_edges_of_a_gap(self):
        line = Timeline()
        for seq in (*range(8), *range(10, 18)):
            line.append(sample(seq, (seq * 47) % 101))
        before, after = segments(aggregate(line.points, 1, "cpu"))
        self.assertEqual((before[-1].seq, after[0].seq), (7, 10))
        self.assertTrue(after[0].gap)
        self.assertIs(after[-1], line.points[-1])

    def test_missing_metric_inside_a_dense_bucket_does_not_join_its_neighbors(self):
        line = Timeline()
        for seq, cpu in enumerate((10, 5, None, 20, 0, None, 0, 21, 50, 15)):
            line.append(sample(seq, cpu))
        drawn = aggregate(line.points, 1, "cpu")
        self.assertEqual([p.cpu for p in drawn], [10, 5, None, 20, 0, None, 0, 21, 50, 15])

    def test_late_peak_cannot_erase_a_break_when_zoomed_out(self):
        line = Timeline()
        for seq, value in ((1, 4), (2, 12), (4, 5), (5, 91), (6, 2)):
            line.append(sample(seq, value))
        drawn = aggregate(line.points, 1, "cpu")
        self.assertEqual(len(segments(drawn)), 2)
        self.assertEqual(select_peak(drawn, "cpu").seq, 5)
        self.assertEqual(select_peak(drawn, "cpu").wall_ms, line.points[3].wall_ms)
        self.assertIs(drawn[-1], line.points[-1])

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
        self.assertLessEqual(len(point.tasks), 4 * 2 + 1)  # No I/O readings.

    def test_busy_readers_cannot_hide_writers_or_the_reverse(self):
        frame = sample(1)
        base = frame["processes"][0]
        for busy, other in (("read", "write"), ("write", "read")):
            with self.subTest(busy=busy):
                frame["processes"] = [
                    dict(base, pid=i, cpu=10, rss=2000, io_rates={busy: 50, other: 0})
                    for i in range(1, 6)
                ] + [
                    dict(base, pid=i, cpu=0, rss=20, io_rates={busy: 0, other: 50 - i})
                    for i in range(6, 16)
                ]
                point = digest(frame, set())
                self.assertEqual(sorted(t.pid for t in point.tasks), list(range(1, 11)))
                leader = max(point.tasks, key=lambda t: getattr(t, other))
                self.assertEqual((leader.pid, getattr(leader, other)), (6, 44))

    def test_combined_ranking_needs_both_directions_and_deduplicates_pins(self):
        frame = sample(1)
        base = frame["processes"][0]
        pairs = [(900, None), (None, 800), (80, 70), (0, 0), (None, None)]
        frame["processes"] = [
            dict(base, pid=i, cpu=None, rss=None, io_rates={"read": read, "write": write})
            for i, (read, write) in enumerate(pairs, 1)
        ]
        point = digest(frame, {("demo", 2, 1), ("demo", 5, 1)}, top=1)
        self.assertEqual(sorted(t.pid for t in point.tasks), [1, 2, 3, 5])
        self.assertEqual(sorted(t.pid for t in point.tasks if t.pinned), [2, 5])
        self.assertEqual([t.io_rate for t in point.tasks if t.io_rate is not None], [150])

    def test_disjoint_rankings_and_pins_have_a_fixed_upper_bound(self):
        frame = sample(1)
        base = frame["processes"][0]
        frame["processes"] = [
            dict(base, pid=i, cpu=int(i < 5), rss=int(5 <= i < 9),
                 io_rates={"read": read, "write": write})
            for i, (read, write) in enumerate(
                [(0, 0)] * 8 + [(90, 0), (0, 90), (60, 60)] * 4 + [(0, 0)] * 120, 1
            )
        ]
        point = digest(frame, {("demo", 126, 1)}, top=4)
        self.assertEqual(sorted(t.pid for t in point.tasks), [*range(1, 21), 126])

    def test_equal_readings_use_the_same_pid_order_as_the_chart(self):
        frame = sample(1)
        base = frame["processes"][0]
        frame["processes"] = [
            dict(base, pid=i, io_rates={"read": 42, "write": 3}) for i in reversed(range(1, 21))
        ]
        self.assertEqual([t.pid for t in digest(frame, set(), top=2).tasks], [1, 2])
