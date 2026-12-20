import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from devices import graphics
from history import digest
from probe import Probe, client_rates, current


def client(value, *, owner=18, number=3):
    return {
        "client": number,
        "owners": [[9, owner]],
        "device": "0000:00:02.0",
        "engines": {"render": value},
        "memory": {},
    }


def sample(t, row):
    return {"time": t, "clients": [row], "gpu_busy": 42, "gpu_state": "活动", "mode": "balanced"}


class ProbeTests(unittest.TestCase):
    def test_no_worker_does_not_probe_or_change_mode_until_explicit_retry(self):
        ready = threading.Event()
        with patch("probe.Thread", side_effect=RuntimeError) as denied:
            probe = Probe(notify=ready.set)
            self.assertIn("F5", probe.snapshot()["error"])
            self.assertNotIn("gpu_busy", probe.snapshot())
            probe.configure("off")
            self.assertIn("已关闭", probe.snapshot()["gpu_state"])
            self.assertEqual(denied.call_count, 1)
        modes = []

        def read(probe, mode):
            modes.append(mode)
            return {"mode": mode, "time": time.clock_gettime(time.CLOCK_BOOTTIME)}

        with patch.object(Probe, "_run", read):
            try:
                probe.retry()
                self.assertTrue(ready.wait(3))
                worker = probe.worker
                self.assertNotIn("error", probe.snapshot())
                probe.retry()
                self.assertIs(probe.worker, worker)
                self.assertEqual(modes, ["off"])
            finally:
                probe.close()
        self.assertFalse(worker.is_alive())

    def test_closing_a_probe_that_never_started_prevents_late_retry(self):
        with patch("probe.Thread", side_effect=MemoryError) as denied:
            probe = Probe(mode="off")
            probe.close()
            probe.retry()
            self.assertIsNone(probe.worker)
            self.assertEqual(denied.call_count, 1)

    def test_delayed_clock_read_does_not_discard_live_values_or_restart_the_probe(self):
        # The thread was descheduled between the two clock reads, without a suspend.
        probe = Probe.__new__(Probe)
        probe.worker = threading.current_thread()
        probe.lock = threading.Lock()
        probe.wake = threading.Event()
        probe.mode = "balanced"
        probe.generation = 0
        probe.sleep_offset = None
        probe.last = sample(12, client(0))
        with (
            patch("probe.time.clock_gettime", side_effect=[13, 14, 15]),
            patch("probe.time.monotonic", side_effect=[1, 1, 1.1, 2.1, 3, 3]),
        ):
            for _ in range(3):
                self.assertEqual(probe.snapshot()["gpu_busy"], 42)
        self.assertFalse(probe.wake.is_set())
        self.assertEqual(probe.generation, 0)

    def test_short_suspend_invalidates_sensors_before_their_normal_expiry(self):
        ready, restart, release = (threading.Event() for _ in range(3))
        offset = 0
        clock = time.clock_gettime
        calls = []

        def boot_time(which):
            return clock(which) + offset

        def read(probe, mode):
            calls.append(mode)
            if len(calls) > 1:
                restart.set()
                release.wait(4)
            data = sample(boot_time(time.CLOCK_BOOTTIME), client(500 * len(calls)))
            data.update(mode=mode, wall_ms=12000, frequencies={"cpu0": 3100})
            return data

        with patch("probe.time.clock_gettime", boot_time), patch.object(Probe, "_run", read):
            probe = Probe(mode="eco", notify=ready.set)
            try:
                self.assertTrue(ready.wait(3))
                self.assertEqual(probe.snapshot()["gpu_busy"], 42)
                ready.clear()
                offset = 7
                stale = probe.snapshot()
                self.assertNotIn("gpu_busy", stale)
                self.assertNotIn("clients", stale)
                self.assertNotIn("frequencies", stale)
                self.assertTrue(stale["stale"])
                self.assertEqual(stale["wall_ms"], 12000)
                frame = {
                    "boot": "test",
                    "wall_ms": 19000,
                    "elapsed_ms": 19000,
                    "sequence": 2,
                    "processes": [],
                    "hardware": stale,
                }
                point = digest(frame, set())
                self.assertIsNone(point.gpu)
                self.assertIsNone(point.cpu_mhz)
                self.assertTrue(restart.wait(3))
                for _ in range(5):
                    self.assertNotIn("gpu_busy", probe.snapshot())
                release.set()
                self.assertTrue(ready.wait(3))
                self.assertEqual(calls, ["eco", "eco"])
                self.assertEqual(probe.snapshot()["clients"][0]["usage"], {})
            finally:
                release.set()
                probe.close()

    def test_probe_started_before_suspend_cannot_publish_a_late_reading(self):
        started, release, ready = (threading.Event() for _ in range(3))
        offset = 0
        clock = time.clock_gettime
        calls = []

        def boot_time(which):
            return clock(which) + offset

        def read(probe, mode):
            calls.append(mode)
            if len(calls) == 1:
                started.set()
                release.wait(4)
            # The helper can timestamp the result after its slowest device read.
            return {
                "mode": mode,
                "time": boot_time(time.CLOCK_BOOTTIME),
                "gpu_state": str(len(calls)),
            }

        with patch("probe.time.clock_gettime", boot_time), patch.object(Probe, "_run", read):
            probe = Probe(mode="off", notify=ready.set)
            try:
                self.assertTrue(started.wait(3))
                offset = 3
                release.set()
                self.assertTrue(ready.wait(3))
                self.assertEqual(probe.snapshot()["gpu_state"], "2")
                self.assertEqual(calls, ["off", "off"])
            finally:
                release.set()
                probe.close()

    def test_stale_sample_omits_values_and_keeps_timestamp(self):
        last = sample(15, client(0))
        last["wall_ms"] = 1750000000000
        self.assertEqual(current(last, "balanced", 16)["gpu_busy"], 42)
        expired = current(last, "balanced", 150)
        self.assertIsNone(expired.get("gpu_busy"))
        self.assertIn("过期", expired["gpu_state"])
        self.assertEqual(expired["time"], 15)
        self.assertEqual(expired["wall_ms"], last["wall_ms"])
        self.assertNotIn("clients", expired)

    def test_disable_and_mode_switch_never_reuse_old_result(self):
        last = sample(15, client(0))
        self.assertIn("关闭", current(last, "off", 16)["gpu_state"])
        self.assertIsNone(current(last, "eco", 16).get("gpu_busy"))

    def test_client_ids_and_identity_must_both_match(self):
        before = sample(1, client(100))
        for row in (client(50), client(500, owner=19), client(500, number=2)):
            after = sample(3, row)
            client_rates(before, after)
            self.assertIsNone(row["usage"].get("render"))

    def test_engine_delta_matches_elapsed_nanoseconds(self):
        row = client(500_000_100)
        client_rates(sample(1, client(100)), sample(3, row))
        self.assertEqual(row["usage"]["render"], 25)

    def test_cycle_only_clients_use_the_matching_device_clock(self):
        before, after = client(0), client(500_000_000)
        for row, value in ((before, 1), (after, 2)):
            row.update(
                cycles={"video": value * 600, "render": value * 30, "copy": value * 500000000},
                total_cycles={"video": value * 1000, "render": value * 100},
                max_hz={"copy": 1000000000},
            )
        client_rates(sample(1, before), sample(3, after))
        self.assertEqual(after["usage"], {"render": 25, "video": 60, "copy": 25})
        self.assertEqual(after["basis"]["render"], "time")
        self.assertEqual(after["basis"]["video"], "cycles")
        self.assertEqual(after["basis"]["copy"], "maxfreq")

    def test_ambiguous_cycle_rates_and_clock_reset_are_omitted(self):
        before = client(10)
        before.update(cycles={"v": 30}, total_cycles={"v": 90})
        for busy, total, extra in [
            (20, 105, {}),
            (40, 90, {}),
            (45, 87, {}),
            (43, 120, {"max_hz": {"v": 100}}),
        ]:
            row = client(20)
            row.update(cycles={"v": busy}, total_cycles={"v": total}, **extra)
            client_rates(sample(1, before), sample(2, row))
            self.assertNotIn("v", row["usage"])
        after = client(20)
        after.update(cycles={"v": 200}, total_cycles={"v": 190})
        client_rates(sample(2, before), sample(3, after))
        self.assertNotIn("v", after["usage"])

    def test_drm_rejects_suspend_and_changing_engine_capacity(self):
        a, b = sample(1, client(0)), sample(1000, client(10000000))
        a["monotonic"], b["monotonic"] = 1, 4
        client_rates(a, b)
        self.assertEqual(b["clients"][0]["usage"], {})
        b = sample(3, client(10000000))
        b["clients"][0]["capacity"] = {"render": 2}
        client_rates(a, b)
        self.assertEqual(b["clients"][0]["usage"], {})

    def test_multiple_engines_and_shared_buffers_keep_their_units(self):
        row = client(3_000_000_000)
        before = client(0)
        for item in (row, before):
            item["capacity"] = {"render": 2}
            item["owners"].append([10, 30])
        row.update(memory={"vram": 4096}, shared={"vram": 3072}, allocated={"vram": 8192})
        frame = sample(3, row)
        frame["cards"] = [{"vendor": "AMD", "card": "card0", "pci": row["device"], "state": "活动"}]
        client_rates(sample(1, before), frame)
        sections = list(graphics(frame, True, [{"pid": 9, "start": 18, "name": "player"}]))
        entries = sections[1][1]
        self.assertEqual(len(entries), 1)
        self.assertIn("共享", entries[0][0])
        self.assertIn("player", entries[0][0])
        self.assertIn("150.0% · 忙碌时间", entries[0][1])
        for field in ("驻留 4.0 KiB", "申请 8.0 KiB", "共享 3.0 KiB"):
            self.assertIn(field, entries[0][2])

    def test_drm_recovery_does_not_double_count_a_transient_decrease(self):
        middle = sample(2, client(50))
        client_rates(sample(1, client(100)), middle)
        after = sample(3, client(100))
        client_rates(middle, after)
        self.assertEqual(after["clients"][0]["usage"]["render"], 0)

    def test_hung_helper_times_out_and_stops_on_close(self):
        seen = threading.Event()
        command = [sys.executable, "-B", "-c", "import time;time.sleep(10)"]
        probe = Probe(command=command, timeout=0.18, notify=seen.set)
        try:
            self.assertTrue(seen.wait(4))
            self.assertIn("超时", probe.snapshot()["gpu_state"])
        finally:
            probe.close()
        self.assertFalse(probe.worker.is_alive())

    def test_explicit_stop_reaps_active_worker(self):
        command = [sys.executable, "-B", "-c", "import time;time.sleep(10)"]
        probe = Probe(command=command)
        try:
            self.assertTrue(probe.started.wait(3))
            pid = probe.child.pid
        finally:
            probe.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_mode_change_discards_late_response(self):
        command = [
            sys.executable,
            "-B",
            "-c",
            (
                "import sys,json,time;mode=sys.argv[1];time.sleep(.2);"
                "print(json.dumps(dict(mode=mode,gpu_state=mode,time=time.clock_gettime(time.CLOCK_BOOTTIME))))"
            ),
        ]
        ready = threading.Event()
        probe = Probe(command=command, notify=ready.set)
        try:
            self.assertTrue(probe.started.wait(3))
            probe.configure("eco")
            self.assertTrue(ready.wait(4))
            self.assertEqual(probe.snapshot()["gpu_state"], "eco")
        finally:
            probe.close()
