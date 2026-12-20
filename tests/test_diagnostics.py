"""History evidence must say what was measured and what was not."""

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from archive import ArchiveError, decode, encode
from diagnostics import missing
from history import digest, events
from test_history import sample


def point(seq, cpu=4, **changes):
    f = sample(seq, cpu)
    f["system"]["swap_in_bps"] = 4096
    f["system"]["swap_out_bps"] = 8192
    f["hardware"] = {
        "wall_ms": f["wall_ms"] - 320,
        "frequencies": {"cpu0": 2200, "cpu1": 3200, "cpu2": None},
        "sensors": [
            {"chip": "coretemp", "unit": "°C", "value": 65},
            {"chip": "k10temp", "unit": "°C", "value": 56},
            {"chip": "coretemp", "unit": "RPM", "value": 2100},
            {"chip": "nvme", "unit": "°C", "value": 93},
        ],
        "gpu_busy": 6.5,
        "cards": [{"temperature": 31}, {"temperature": 45}],
    }
    return dataclasses.replace(digest(f, set()), **changes)


class DiagnosticTests(unittest.TestCase):
    def test_memory_and_each_network_direction_report_absence_but_not_zero(self):
        labels = {"memory": "内存占用", "net_down": "网络接收", "net_up": "网络发送"}
        for field, label in labels.items():
            with self.subTest(field=field):
                values = dict.fromkeys(labels, 0)
                values[field] = None
                reading = point(1, cpu=94, **values)
                alert, = events([reading])
                self.assertEqual(missing(reading), alert.missing)
                self.assertEqual(set(alert.missing.split("、")) & set(labels.values()), {label})

    def test_context_uses_only_recognized_cpu_sensors_and_valid_frequencies(self):
        p = point(3)
        self.assertEqual((p.cpu_temp, p.cpu_mhz, p.gpu_temp), (65, 2700, 45))
        self.assertEqual(p.sensor_ms, p.wall_ms - 320)
        self.assertEqual((p.swap_in, p.swap_out), (4096, 8192))
        p = digest(sample(1), set())
        self.assertIsNone(p.cpu_mhz)
        self.assertIsNone(p.cpu_temp)

    def test_new_records_round_trip_and_old_records_do_not_gain_fake_telemetry(self):
        p = point(1, cpu_temp=-2.5)
        self.assertEqual(decode(encode(p)), p)
        old = decode(encode(p, version=1))
        self.assertIsNone(old.sensor_ms)
        self.assertIsNone(old.swap_in)
        self.assertEqual(old.tasks, p.tasks)
        for bad in ({"cpu_temp": 500}, {"cpu_mhz": -1}, {"sensor_ms": "unknown"}):
            with self.assertRaises(ArchiveError):
                decode(encode(dataclasses.replace(p, **bad)))

    def test_peak_is_not_the_first_threshold_crossing(self):
        p = [point(i, value, cpu_psi=25) for i, value in enumerate((86, 99, 90))]
        (alert,) = events(p)
        self.assertEqual(alert.peak.key, p[1].key)
        self.assertEqual(alert.coverage_ms, 3000)
        self.assertEqual(alert.count, 3)
        self.assertIn("疑似", alert.assessment)
        self.assertIn("editor", alert.related)
        self.assertIn("99.0%", alert.reading)
        self.assertIn("MHz", alert.context)
        self.assertIn("°C", alert.context)

    def test_peak_chart_follows_the_trigger_instead_of_the_previous_chart(self):
        for reading, metric in [
            ({"cpu": 96}, "cpu"),
            ({"cpu": None, "cpu_psi": 32}, "cpu_psi"),
            ({"memory": 94}, "memory"),
            ({"memory": 32, "mem_psi": 92}, "mem_psi"),
            ({"swap_in": 3 << 20}, "swap_in"),
            ({"swap_in": 3 << 20, "swap_out": 4 << 20}, "swap_out"),
            ({"disk_read": 23 << 20, "disk_write": 10 << 20}, "disk_read"),
            ({"disk_read": None, "disk_write": 50 << 20, "io_psi": 2}, "disk_write"),
            ({"io_psi": 12}, "io_psi"),
            ({"gpu": 97}, "gpu"),
            ({"cpu_temp": 95, "gpu_temp": None}, "cpu_temp"),
            ({"cpu_temp": 93, "gpu_temp": 96}, "gpu_temp"),
        ]:
            with self.subTest(metric=metric):
                (alert,) = events([point(1, **reading)])
                self.assertEqual(alert.metric, metric)
                self.assertIsNotNone(getattr(alert.peak, metric))

    def test_trigger_and_time_are_taken_from_the_peak_not_the_first_sample(self):
        start = point(1, memory=93)
        peak = point(2, memory=65, mem_psi=43)
        (alert,) = events([start, peak])
        self.assertEqual((alert.metric, alert.peak.key), ("mem_psi", peak.key))

    def test_below_threshold_readings_cannot_move_the_peak(self):
        for metric, high, low in (
            ("cpu_psi", {"cpu": 40, "cpu_psi": 70}, {"cpu": 60, "cpu_psi": 12}),
            ("memory", {"memory": 99, "mem_psi": 0}, {"memory": 91, "mem_psi": 4}),
            ("memory", {"memory": 99}, {"memory": 91, "swap_in": 900_000}),
            ("swap_in", {"swap_in": 9 << 20}, {"mem_psi": 3, "swap_in": 2 << 20}),
            (
                "disk_write",
                {"disk_write": 100 << 20},
                {"io_psi": 1, "disk_write": 33 << 20},
            ),
        ):
            for peak_index in (0, 1):
                with self.subTest(metric=metric, high=high, order=peak_index):
                    points = [
                        point(i, **(high if i == peak_index else low)) for i in range(2)
                    ]
                    (alert,) = events(points)
                    self.assertEqual(alert.metric, metric)
                    self.assertIs(alert.peak, points[peak_index])

    def test_peak_follows_the_plotted_direction_and_keeps_the_first_tie(self):
        for metric, high, low in (
            (
                "swap_in",
                {"swap_in": 9 << 20},
                {"swap_in": 5 << 20, "swap_out": 6 << 20},
            ),
            (
                "disk_read",
                {"disk_read": 50 << 20},
                {"disk_read": 30 << 20, "disk_write": 31 << 20},
            ),
            (
                "disk_write",
                {"disk_read": 20 << 20, "disk_write": 20 << 20},
                {"disk_read": 18 << 20, "disk_write": 19 << 20},
            ),
            ("cpu", {"cpu": 95, "cpu_psi": 10}, {"cpu": 95, "cpu_psi": 30}),
            ("mem_psi", {"mem_psi": 17}, {"mem_psi": 17, "memory": 99}),
        ):
            with self.subTest(metric=metric):
                first = point(1, **high)
                (alert,) = events([first, point(2, **low)])
                self.assertEqual(alert.metric, metric)
                self.assertIs(alert.peak, first)

    def test_primary_trigger_takes_precedence_even_when_it_arrives_late(self):
        for metric, low, high in (
            ("cpu", {"cpu_psi": 92}, {"cpu": 85}),
            ("mem_psi", {"swap_out": 14 << 20}, {"mem_psi": 5}),
            ("swap_out", {"memory": 99}, {"swap_out": 1 << 20, "swap_in": 1 << 20}),
            ("io_psi", {"disk_read": 800 << 20}, {"io_psi": 5}),
        ):
            with self.subTest(metric=metric):
                second = point(2, **high)
                (alert,) = events([point(1, **low), second])
                self.assertEqual(alert.metric, metric)
                self.assertIs(alert.peak, second)

    def test_single_process_peak_is_not_whole_machine_cpu(self):
        base = point(1, cpu=24)
        task = dataclasses.replace(base.tasks[0], cpu=186.8)
        busy = dataclasses.replace(base, tasks=(*base.tasks, task))
        (alert,) = events([busy])
        self.assertEqual(alert.metric, "max_task_cpu")
        self.assertEqual(getattr(alert.peak, alert.metric), 186.8)
        self.assertIsNone(dataclasses.replace(base, tasks=()).max_task_cpu)
        self.assertIsNone(
            dataclasses.replace(
                base, tasks=(dataclasses.replace(task, cpu=None),)
            ).max_task_cpu
        )
        self.assertEqual(
            dataclasses.replace(
                base, tasks=(dataclasses.replace(task, cpu=0),)
            ).max_task_cpu,
            0,
        )

    def test_partial_io_is_not_reported_as_a_known_total(self):
        p = point(1, io_psi=18)
        partial = dataclasses.replace(p.tasks[0], read=2**21, write=None)
        self.assertIsNone(partial.io_rate)
        (alert,) = events([dataclasses.replace(p, tasks=(partial,))])
        self.assertNotIn("editor", alert.related)
        self.assertEqual(dataclasses.replace(partial, write=0).io_rate, 2**21)

    def test_sparse_archive_gaps_and_restarts_never_become_continuous_pressure(self):
        alerts = events(
            [
                point(1, 95),
                point(8, 91),
                point(9, 92, gap="暂停"),
                point(10, 99, boot="changed"),
            ]
        )
        self.assertEqual([a.coverage_ms for a in alerts], [1000] * 4)

    def test_high_memory_alone_is_not_a_proven_bottleneck(self):
        (alert,) = events([point(2, memory=97.5, cpu_temp=None, mem_psi=None)])
        self.assertIn("同期", alert.assessment)
        self.assertIn("内存 PSI", alert.missing)
        self.assertIn("CPU 温度", alert.missing)
        self.assertIn("换入", alert.reading)
        self.assertIn("换出", alert.reading)
        self.assertIn("PSS", alert.hint)

    def test_held_gpu_reading_is_not_a_second_measurement(self):
        start = point(1, gpu=96)
        again = point(2, gpu=96, sensor_ms=start.sensor_ms)
        (alert,) = events([start, again])
        self.assertEqual(alert.count, 1)
        self.assertIsNone(alert.coverage_ms)
        self.assertIn("不可", alert.related)
        self.assertNotIn("editor", alert.related)

    def assert_unknown_probe_count(self, alert):
        self.assertIsNone(alert.count)
        self.assertIsNone(alert.coverage_ms)
        self.assertIn("持续时间未知", alert.duration)
        self.assertNotIn("次独立探测", alert.duration)
        self.assertNotIn("单点", alert.duration)

    def test_v1_gpu_peak_uses_all_readings_without_inventing_probe_times(self):
        rows = [
            decode(encode(point(i, gpu=value), version=1))
            for i, value in enumerate((91, 99, 93), 1)
        ]
        self.assertTrue(all(p.sensor_ms is None for p in rows))
        (alert,) = events(rows)
        self.assertEqual(alert.peak.key, rows[1].key)
        self.assertEqual(alert.last.key, rows[-1].key)
        self.assertIn("99.0%", alert.reading)
        self.assertIn("采集时间未知", alert.context)
        self.assert_unknown_probe_count(alert)

    def test_mixed_archive_does_not_recount_a_held_probe_across_a_v1_row(self):
        first = decode(encode(point(1, gpu=92), version=2))
        old = decode(encode(point(2, gpu=97), version=1))
        held = decode(encode(point(3, gpu=99, sensor_ms=first.sensor_ms)))
        fresh = decode(encode(point(4, gpu=98)))
        (alert,) = events([first, old, held])
        self.assertEqual(alert.peak.key, old.key)
        self.assertEqual(alert.last.key, held.key)
        self.assert_unknown_probe_count(alert)
        (alert,) = events([first, old, held, fresh])
        self.assertEqual(alert.peak.key, fresh.key)
        self.assert_unknown_probe_count(alert)

    def test_missing_sensor_times_do_not_hide_temperature_peaks(self):
        first = decode(encode(point(1, cpu_temp=92, sensor_ms=None), version=2))
        hot = decode(encode(point(2, gpu_temp=98, sensor_ms=None)))
        later = decode(encode(point(3, cpu_temp=95)))
        (alert,) = events([first, hot, later])
        self.assertEqual(alert.peak.key, hot.key)
        self.assertEqual(alert.metric, "gpu_temp")
        self.assertIn("98.0 °C", alert.reading)
        self.assert_unknown_probe_count(alert)

    def test_sensor_gap_resets_unknown_count_and_keeps_known_probes_distinct(self):
        for field in ("gpu", "cpu_temp"):
            with self.subTest(field=field):
                rows = [
                    point(1, sensor_ms=None, **{field: 99}),
                    point(2, gap="暂停", sensor_ms=0, **{field: 90}),
                    point(3, sensor_ms=0, **{field: 90}),
                    point(4, sensor_ms=2100, **{field: 96}),
                ]
                old, current = events(decode(encode(p)) for p in rows)
                self.assert_unknown_probe_count(old)
                self.assertEqual(current.first.key, rows[1].key)
                self.assertEqual(current.peak.key, rows[3].key)
                self.assertEqual(current.count, 2)
                self.assertIn("2 次独立探测", current.duration)
                self.assertIsNone(current.coverage_ms)

    def test_simultaneous_signals_and_missing_process_io_remain_distinguishable(self):
        alert_set = events([point(1, 98, io_psi=12, swap_out=2**22, cpu_temp=96)])
        self.assertEqual(len(alert_set), 4)
        disk = next(a for a in alert_set if a.title == "磁盘活动")
        self.assertNotIn("editor", disk.related)
        self.assertIn("进程", disk.related)
        self.assertIn("磁盘", disk.missing)
        self.assertTrue(all(a.hint for a in alert_set))
