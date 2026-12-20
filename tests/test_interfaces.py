import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from devices import network
from history import digest


def interface(name, physical, rx, tx, status):
    return {
        "name": name,
        "physical": physical,
        "rx": 12500,
        "tx": 4500,
        "rx_bps": rx,
        "tx_bps": tx,
        "rate_status": status,
    }


def frame(*rows):
    return {
        "boot": "example",
        "sequence": 12,
        "wall_ms": 60000,
        "elapsed_ms": 60000,
        "processes": [],
        "system": {"interfaces": {row["name"]: row for row in rows}},
    }


class InterfaceTests(unittest.TestCase):
    def test_unreadable_counters_are_explained_and_exclude_partial_totals(self):
        for problem, reason in [
            ("InvalidData", "不完整"),
            ("PermissionDenied", "权限"),
            ("NotFound", "未提供"),
            ("Other", "读取失败"),
        ]:
            with self.subTest(problem=problem):
                sample = frame(interface("net0", True, 120, 160, "ok"))
                sample["system"]["errors"] = {"/proc/net/dev": problem}
                sections = dict(network(sample["system"], True, False))
                self.assertIn("网络计数器", sections)
                self.assertIn(reason, sections["网络计数器"][0][1])
                self.assertIn("收 120 B/s", sections["设备接口"][0][1])
                point = digest(sample, set())
                self.assertIsNone(point.net_up)
                self.assertIsNone(point.net_down)

    def test_unknown_device_is_listed_and_does_not_create_a_partial_total(self):
        sample = frame(
            interface("net0", True, 20, 0, "ok"),
            interface("net1", None, None, None, "unknown_identity"),
        )
        sections = dict(network(sample["system"], True, False))
        self.assertIn("类型未确认", sections)
        (row,) = sections["类型未确认"]
        self.assertEqual(row[0], "net1")
        self.assertIn("身份", row[2])
        self.assertIn("12.2 KiB", row[2])
        point = digest(sample, set())
        self.assertIsNone(point.net_down)
        self.assertIsNone(point.net_up)
        self.assertEqual(point.sources[1], 1)

    def test_virtual_link_is_not_added_to_hardware_traffic(self):
        sample = frame(
            interface("net0", True, 1200, 0, "ok"),
            interface("tunnel", False, 1200, 100, "ok"),
        )
        point = digest(sample, set())
        self.assertEqual((point.net_down, point.net_up), (1200, 0))
        (row,) = dict(network(sample["system"], False, True))["设备接口"]
        self.assertIn("9.6 kbit/s", row[1])
        self.assertIn("0 bit/s", row[1])

    def test_reset_direction_does_not_hide_valid_zero_in_the_other_direction(self):
        sample = frame(interface("net0", True, None, 0, "rx_reset"))
        (row,) = dict(network(sample["system"], True, False))["设备接口"]
        self.assertIn("收 —", row[1])
        self.assertIn("发 0 B/s", row[1])
        self.assertIn("接收计数回退", row[2])
        point = digest(sample, set())
        self.assertIsNone(point.net_down)
        self.assertEqual(point.net_up, 0)

    def test_a_fresh_or_replaced_device_has_an_explanation_beside_its_totals(self):
        for status, message in [
            ("changed", "接口已变化"),
            ("baseline", "等待"),
            ("counter_reset", "收发计数回退"),
            ("tx_reset", "发送计数回退"),
        ]:
            with self.subTest(status=status):
                sample = frame(interface("net0", False, None, None, status))
                (row,) = dict(network(sample["system"], True, False))["回环与虚拟接口"]
                self.assertIn("累计收", row[2])
                self.assertIn(message, row[2])
