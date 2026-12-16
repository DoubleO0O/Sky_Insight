import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from details import (
    Changed,
    endpoint,
    file_users,
    inspect_task,
    observed_identity,
    parse_memory,
    read_connections,
    reveal_arguments,
    verify_path,
)


class DetailsTests(unittest.TestCase):
    def test_rollup_uss_excludes_shared_pages_and_shows_hugetlb_separately(self):
        record = parse_memory(
            "Rss: 54 kB\nPss: 40 kB\nPrivate_Clean: 2 kB\nPrivate_Dirty: 24 kB\n"
            "Shared_Dirty: 28 kB\nShared_Clean: 0 kB\nPrivate_Hugetlb: 4096 kB\nSwap: 3 kB\n"
        )
        self.assertEqual(record["uss"], 26 * 1024)
        self.assertEqual(record["shared"], 28 * 1024)
        self.assertEqual(record["Pss"], 40 * 1024)
        self.assertEqual(record["Private_Hugetlb"], 4096 * 1024)

    def test_partial_and_invalid_rollups_do_not_fabricate_a_sum(self):
        result = parse_memory("Private_Clean: 0 kB\nPrivate_Dirty: -1 kB\nShared_Clean: 1 B\nSwap: 0 kB")
        self.assertIsNone(result["uss"])
        self.assertIsNone(result["shared"])
        self.assertEqual(result["Swap"], 0)

    def test_procfs_ip_words_and_network_ports(self):
        self.assertEqual(endpoint("0100007F:20FB"), "127.0.0.1:8443")
        self.assertEqual(endpoint("00000000000000000000000001000000:0050"), "[::1]:80")
        with self.assertRaises(ValueError):
            endpoint("01:0010")

    def test_connections_match_visible_descriptors_only(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            (root / "net").mkdir()
            (root / "net/tcp").write_text(
                "header\n 0: 0100007F:1234 00000000:0000 0A 0 0 0 1000 0 345\n"
                " 1: 0100007F:4321 0100007F:0011 01 0 0 0 1000 0 456\n"
            )
            connections, warnings = read_connections(root, {345: [8, 10]})
            self.assertTrue(any("UDP" in warning for warning in warnings))
            self.assertEqual(len(connections), 1)
            self.assertEqual(connections[0]["local"], "127.0.0.1:4660")
            self.assertEqual(connections[0]["fds"], [8, 10])

    def test_no_extra_reads_in_fast_mode(self):
        key = observed_identity(os.getpid())
        with (
            patch("details.read_connections", side_effect=AssertionError("socket scan")),
            patch("details.parse_memory", side_effect=AssertionError("rollup read")),
        ):
            result = inspect_task(key, "basic")
        self.assertTrue(result["executable"]["path"].startswith("/"))
        self.assertNotIn("files", result)
        self.assertNotIn("cmdline", result)

    def test_wrong_boot_or_start_fails_closed(self):
        boot, pid, start = observed_identity(os.getpid())
        for key in (("other", pid, start), (boot, pid, start + 1)):
            with self.assertRaises(Changed):
                inspect_task(key, "memory")

    def test_procfs_reads_real_rollup_on_demand(self):
        result = inspect_task(observed_identity(os.getpid()), "memory")
        self.assertGreater(result["memory"]["Pss"], 0)
        self.assertGreaterEqual(result["memory"]["Rss"], result["memory"]["uss"])

    def test_opened_path_identity_survives_non_ascii_and_rejects_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "文档 - 最近.txt"
            with path.open("wb") as handle:
                result = inspect_task(observed_identity(os.getpid()), "files")
                file = next(r for r in result["files"] if r["fd"] == handle.fileno())
                self.assertEqual(verify_path(file), str(path))
                self.assertEqual(
                    reveal_arguments(file), ["/usr/bin/sky-harbor", "--select", "--", str(path)]
                )
                path.rename(path.with_suffix(".old"))
                with self.assertRaises(Changed):
                    verify_path(file)
                path.write_text("replacement")
                with self.assertRaises(Changed):
                    verify_path(file)

    def test_reverse_lookup_finds_owner_once_even_with_multiple_handles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "测试.dat"
            with path.open("wb"), path.open("rb"):
                result = file_users(path, candidates=[os.getpid()])
                self.assertEqual(len(result["owners"]), 1)
                self.assertEqual(result["owners"][0]["count"], 2)
                self.assertEqual(result["owners"][0]["pid"], os.getpid())
            self.assertFalse(file_users(path, candidates=[os.getpid()])["owners"])

    def test_real_local_socket_without_network_traffic(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            result = inspect_task(observed_identity(os.getpid()), "connections")
            match = next(c for c in result["connections"] if sock.fileno() in c["fds"])
            self.assertEqual(match["local"], f"127.0.0.1:{port}")
            self.assertNotIn("throughput", match)

    def test_only_absolute_concrete_files_can_be_revealed(self):
        with self.assertRaises(Changed):
            reveal_arguments({"path": "--danger", "inode": 12, "device": 9})
