import csv
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from devices import storage
from history import digest
from report import Report


def sample():
    return {
        "boot": "example",
        "sequence": 5,
        "wall_ms": 5000,
        "elapsed_ms": 5000,
        "processes": [],
        "system": {
            "disks": {
                "sda": {
                    "name": "sda",
                    "major": 8,
                    "minor": 0,
                    "layer": "device",
                    "read_bps": 4096,
                    "write_bps": 0,
                    "rate_status": "ok",
                },
            },
        },
    }


class StorageTests(unittest.TestCase):
    def test_an_unclassified_row_blocks_totals_without_hiding_the_good_disk(self):
        frame = sample()
        system = frame["system"]
        system["disks"]["sdb"] = {
            "name": "sdb",
            "major": 8,
            "minor": 16,
            "layer": "unknown",
            "rate_status": "unknown_identity",
        }
        point = digest(frame, set())
        self.assertEqual((point.disk_read, point.disk_write), (None, None))
        self.assertEqual(point.sources[0], 1)
        sections = dict(storage(system, {}, True))
        self.assertIn("4.0 KiB/s", sections["整盘"][0][1])
        self.assertIn("身份", sections["未知"][0][2])
        self.assertIn("暂停合计", sections["磁盘计数器"][0][2])

    def test_counter_file_problems_exclude_partial_totals_and_explain_the_gap(self):
        for issue, reason in [
            ("PermissionDenied", "权限"),
            ("NotFound", "未提供"),
            ("InvalidData", "不完整"),
            ("Other", "读取失败"),
        ]:
            with self.subTest(issue=issue):
                frame = sample()
                system = frame["system"]
                system["errors"] = {"/proc/diskstats": issue}
                point = digest(frame, set())
                self.assertEqual((point.disk_read, point.disk_write), (None, None))
                sections = dict(storage(system, {}, False))
                self.assertIn(reason, sections["磁盘计数器"][0][1])
                self.assertIn("4.1 kB/s", sections["整盘"][0][1])

    def test_partition_or_mapping_with_missing_rates_does_not_mask_a_known_total(self):
        frame = sample()
        for layer in ("partition", "mapped", "virtual"):
            frame["system"]["disks"][layer] = {"layer": layer, "read_bps": None, "write_bps": 2048}
        frame["system"]["errors"] = {"/proc/net/dev": "PermissionDenied"}
        point = digest(frame, set())
        self.assertEqual((point.disk_read, point.disk_write), (4096, 0))

    def test_unreadable_diskstats_still_shows_usable_mounts(self):
        system = {"errors": {"/proc/diskstats": "PermissionDenied"}}
        mount = {"device": "8:1", "mount": "/", "type": "ext4", "capacity": 4096, "available": 2048}
        sections = list(storage(system, {"mounts": [mount]}, True))
        self.assertEqual(sections[0][0], "磁盘计数器")
        self.assertIn("2.0 KiB", sections[-1][1][0][2])

    def test_reports_keep_partial_samples_out_of_peaks_and_preserve_recovery_zeros(self):
        frame = sample()
        frame["system"]["errors"] = {"/proc/diskstats": "InvalidData"}
        partial = digest(frame, set())
        frame.update(sequence=6, wall_ms=6000, elapsed_ms=6000)
        frame["system"]["errors"].clear()
        frame["system"]["disks"]["sda"]["read_bps"] = 0
        idle = digest(frame, set())
        report = Report([partial, idle], ("disk_read", "disk_write"))
        data = json.loads(b"".join(report.chunks("json")))
        for field in ("disk_read", "disk_write"):
            self.assertEqual(data["missing"][field], 1)
            self.assertEqual(data["peaks"][field], {"wall_ms": 6000, "value": 0})
            self.assertIsNone(data["samples"][0]["values"][field])
            self.assertEqual(data["samples"][1]["values"][field], 0)
        rows = csv.DictReader(io.StringIO(b"".join(report.chunks("csv")).decode("utf-8-sig")))
        self.assertEqual(
            [(row["status"], row["value"]) for row in rows],
            [("缺测", ""), ("缺测", ""), ("有效", "0"), ("有效", "0")],
        )
