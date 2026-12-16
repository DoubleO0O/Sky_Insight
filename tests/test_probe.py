import os
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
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
