"""History evidence must say what was measured and what was not."""

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from archive import ArchiveError, decode, encode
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
        for bad in (dict(cpu_temp=500), dict(cpu_mhz=-1), dict(sensor_ms="unknown")):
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

    def test_simultaneous_signals_and_missing_process_io_remain_distinguishable(self):
        alert_set = events([point(1, 98, io_psi=12, swap_out=2**22, cpu_temp=96)])
        self.assertEqual(len(alert_set), 4)
        disk = next(a for a in alert_set if a.title == "磁盘活动")
        self.assertNotIn("editor", disk.related)
        self.assertIn("进程", disk.related)
        self.assertIn("磁盘", disk.missing)
        self.assertTrue(all(a.hint for a in alert_set))
