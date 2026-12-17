"""Fixed NVIDIA CLI readings. No device or driver is accessed by these tests."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import hardware
from devices import graphics

ADDRESS = "0000:01:00.0"


class VendorTests(unittest.TestCase):
    def test_pci_display_controller_without_a_drm_node_is_not_invisible(self):
        with tempfile.TemporaryDirectory() as directory:
            sysfs = Path(directory)
            path = sysfs / "bus/pci/devices" / ADDRESS
            (path / "power").mkdir(parents=True)
            (path / "vendor").write_text("0x10de")
            (path / "class").write_text("0x030200")
            (path / "power/runtime_status").write_text("suspended")
            with patch.object(hardware, "vendor_query", side_effect=AssertionError("unexpected probe")):
                for mode in ("eco", "balanced"):
                    cards = hardware.gpus(sysfs, mode)
                    self.assertEqual(len(cards), 1)
                    self.assertEqual(cards[0]["state"], "休眠")
                    self.assertEqual(cards[0]["pci"], ADDRESS)
                    self.assertNotIn("busy", cards[0])
                (path / "power/runtime_status").write_text("active")
                self.assertNotIn("busy", hardware.gpus(sysfs, "balanced")[0])
                self.assertEqual(hardware.gpus(sysfs, "off"), [])
                (path / "class").write_text("0x040300")
                self.assertEqual(hardware.gpus(sysfs, "balanced"), [])

    def test_only_confirmed_same_user_instances_and_the_requested_gpu_are_shown(self):
        import nvidia

        before = {12: 100, 21: 300, 30: 500}
        after = {12: 100, 21: 301, 36: 502}
        output = """
# gpu  pid  type  sm  mem  enc  dec  jpg  ofa  fb  ccpm  command
# Idx    #   C/G   %    %    %    %    %    %  MB    MB     name
   2    12    G    0   50    -   75    -    -   91     0     never-collect-me
   2    21    C   10   20    -    -    -    -   92     0     replaced
   2    30    C    -    -    -    -    -    -   93     0     gone
   2    36    C   88    0    -    -    -    -   94     0     new
   3    12    G   99    0    -    -    -    -   95     0     different-card
"""
        rows = nvidia.process_rows(output, 2, before, after)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["pid"], row["start"]), (12, 100))
        self.assertEqual(row["engines"], {"sm": 0, "mem": 50, "dec": 75})
        self.assertEqual(row["framebuffer"], "91 MB")
        self.assertNotIn("never-collect", json.dumps(rows))
        card = {"vendor": "NVIDIA", "card": "card1", "state": "活动", "pci": ADDRESS, "processes": rows}
        shown = list(graphics({"cards": [card]}, True, [{"pid": 12, "start": 100, "name": "player"}]))
        self.assertIn("player", str(shown))
        self.assertIn("解码 75%", str(shown))
        self.assertNotIn("编码 0%", str(shown))

    def test_missing_fields_and_out_of_range_counters_never_become_zero(self):
        import nvidia

        self.assertEqual(nvidia.process_rows("bad data", 0, {}, {}), [])
        text = "# gpu pid type sm mem enc dec command\n0 17 C - - 110 - private\n"
        rows = nvidia.process_rows(text, 0, {17: 55}, {17: 55})
        self.assertEqual(rows[0]["engines"], {})
        self.assertNotIn("framebuffer", rows[0])
        self.assertEqual(nvidia.canonical("00000000:0A:00.0"), "0000:0a:00.0")
        self.assertIsNone(nvidia.canonical("10000000:0A:00.0"))

    def test_device_reordering_discards_pid_data_but_keeps_verified_telemetry(self):
        import nvidia

        responses = [
            "0, 00000000:01:00.0, 23, 20, 90, 1234, 56, 7.8\n",
            "# gpu pid type sm mem enc dec command\n0 17 C 12 30 80 3 private\n",
            "00000000:02:00.0\n",
        ]
        with (
            patch.object(nvidia, "run", side_effect=responses),
            patch.object(nvidia, "owners", return_value={17: 55}),
        ):
            data = nvidia.read(ADDRESS, 1.8)
        self.assertEqual(data["busy"], 23)
        self.assertEqual(data["dedicated_used"], 20 << 20)
        self.assertNotIn("processes", data)
        self.assertIn("变化", data["process_note"])

    def test_secondary_timeout_preserves_valid_device_fields_only(self):
        import nvidia

        responses = ["0, 00000000:01:00.0, 101, -1, 90, N/A, 56, NaN\n", TimeoutError()]
        with (
            patch.object(nvidia, "run", side_effect=responses),
            patch.object(nvidia, "owners", return_value={}),
        ):
            data = nvidia.read(ADDRESS, 1.8)
        self.assertEqual(data["temperature"], 56)
        self.assertEqual(data["dedicated_total"], 90 << 20)
        for field in ("busy", "dedicated_used", "watts", "frequency", "processes"):
            self.assertNotIn(field, data)
        self.assertIn("超时", data["process_note"])

    def test_pci_and_drm_are_one_card_and_full_mode_reports_a_power_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            sysfs = Path(directory)
            drm = sysfs / "class/drm/card1/device"
            pci = sysfs / "bus/pci/devices" / ADDRESS
            (drm / "power").mkdir(parents=True)
            (drm / "vendor").write_text("0x10de")
            status = drm / "power/runtime_status"
            status.write_text("suspended")
            pci.mkdir(parents=True)
            (pci / "class").write_text("0x030000")
            (pci / "vendor").write_text("0x10de")

            def query(address, remaining):
                self.assertEqual(address, ADDRESS)
                self.assertGreater(remaining, 0)
                status.write_text("active")
                return {"busy": 0}

            with (
                patch.object(hardware.os.path, "realpath", return_value=str(pci)),
                patch.object(hardware, "vendor_query", side_effect=query) as run,
            ):
                cards = hardware.gpus(sysfs, "full")
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["state"], "休眠 → 活动")
            self.assertEqual(cards[0]["busy"], 0)
            run.assert_called_once()
