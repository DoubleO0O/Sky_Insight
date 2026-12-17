"""Only test locally created connections and synthetic counter snapshots."""

import contextlib
import os
import socket
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import details
import tcp_usage


@contextlib.contextmanager
def local_pair(family=socket.AF_INET):
    host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    with socket.socket(family) as server, socket.socket(family) as client:
        server.bind((host, 0))
        server.listen(1)
        server.settimeout(2)
        client.settimeout(2)
        client.connect(server.getsockname())
        with server.accept()[0] as peer:
            peer.settimeout(2)
            yield client, peer


def task_socket(client):
    key = details.observed_identity(os.getpid())
    items = details.inspect_task(key, "connections")["connections"]
    return key, next(row for row in items if client.fileno() in row["fds"])


class TrafficTests(unittest.TestCase):
    def test_ordinary_connection_listing_never_requests_byte_counters(self):
        with local_pair() as (client, _), patch("details.measure_tcp") as probe:
            _, row = task_socket(client)
            self.assertNotIn("rx_bytes", row)
            probe.assert_not_called()

    def test_closed_or_replaced_descriptor_is_rejected_before_query(self):
        with local_pair() as (client, _):
            key, row = task_socket(client)
            client.close()
            with self.assertRaises(details.Changed):
                details.measure_tcp(key, row)

    def test_requires_selected_live_established_connection_and_opt_in(self):
        with local_pair() as (client, _):
            key, row = task_socket(client)
            request = {"kind": "tcp_usage", "key": key, "connection": row}
            with self.assertRaises(details.Changed):
                details.process_request(request)
            for change in ({"state": "监听"}, {"protocol": "UDP"}, {"inode": 0}, {"fds": []}):
                with self.assertRaises(details.Changed):
                    details.measure_tcp(key, {**row, **change})
            with self.assertRaises(details.Changed):
                details.measure_tcp(("another-boot", key[1], key[2]), row)

    def test_counter_interval_units_and_reset(self):
        start = (1_000_000_000, (23, 502, 6))
        finish = (1_250_000_000, (123, 702, 6))
        result = tcp_usage.difference(start, finish)
        self.assertEqual(result["rx_bytes"], 100)
        self.assertEqual(result["tx_bps"], 800)
        self.assertEqual(result["retransmit_bps"], 0)
        self.assertEqual(result["duration_s"], 0.25)
        with self.assertRaises(tcp_usage.Unavailable):
            tcp_usage.difference(start, (finish[0], (0, 742, 7)))
        with self.assertRaises(tcp_usage.Unavailable):
            tcp_usage.difference(start, start)
        with self.assertRaises(tcp_usage.Unavailable):
            tcp_usage.counters(bytes(208))

    def test_kernel_reply_is_bound_to_the_selected_pair_cookie_uid_and_inode(self):
        family, pair = tcp_usage.identifier(
            {"protocol": "TCP", "local": "127.0.0.1:1234", "peer": "127.0.0.1:4567"}
        )
        cookie = b"identity"
        info = bytearray(216)
        struct.pack_into("=Q", info, 128, 1 << 40)
        struct.pack_into("=QQ", info, 200, 4096, 128)
        message = bytearray(72)
        message[:2] = bytes((family, 1))
        message[4:40] = pair
        message[44:52] = cookie
        struct.pack_into("=II", message, 64, os.geteuid(), 57)
        message += struct.pack("=HH", 5, 7) + bytes(4)
        message += struct.pack("=HH", 220, 2) + info
        header = struct.pack("=IHHII", 16 + len(message), 20, 0, 3, 0)
        data = header + message
        args = [data, family, pair, 57, 3, cookie]
        self.assertEqual(tcp_usage.parse_reply(*args), (cookie, (1 << 40, 4096, 128)))
        other = bytearray(data)
        struct.pack_into("=I", other, 16 + 64, os.geteuid() + 1)
        for index, change in [
            (0, data[:17]),
            (0, other),
            (1, socket.AF_INET6),
            (2, bytes(36)),
            (3, 60),
            (4, 8),
            (5, b"replaced"),
        ]:
            with self.subTest(index=index), self.assertRaises(tcp_usage.Unavailable):
                tcp_usage.parse_reply(*args[:index], change, *args[index + 1 :])

    def test_denied_measurement_does_not_disable_the_connection_list(self):
        with local_pair() as (client, _):
            key, row = task_socket(client)
            with (
                patch("tcp_usage.socket.socket", side_effect=PermissionError),
                self.assertRaisesRegex(details.Changed, "拒绝"),
            ):
                details.measure_tcp(key, row)
            self.assertEqual(task_socket(client)[1], row)

    def test_one_real_local_transfer_has_exact_byte_counts_and_no_endpoints(self):
        with local_pair() as (client, peer):
            key, row = task_socket(client)

            def deliver(_):
                for sender, receiver, count in ((client, peer, 16384), (peer, client, 8192)):
                    sender.sendall(b"x" * count)
                    left = count
                    while left:
                        chunk = receiver.recv(left)
                        self.assertTrue(chunk)
                        left -= len(chunk)

            with patch("tcp_usage.time.sleep", side_effect=deliver):
                result = details.process_request(
                    {"kind": "tcp_usage", "consent": True, "key": key, "connection": row}
                )
            self.assertEqual(result["rx_bytes"], 8192)
            self.assertEqual(result["tx_bytes"], 16384)
            self.assertEqual(result["retransmit_bytes"], 0)
            self.assertTrue(all(type(value) in (int, float) for value in result.values()))

    def test_descriptor_change_during_measurement_discards_partial_samples(self):
        with local_pair() as (client, _):
            key, row = task_socket(client)
            with (
                patch("tcp_usage.time.sleep", side_effect=lambda _: client.close()),
                self.assertRaisesRegex(details.Changed, "描述符"),
            ):
                details.measure_tcp(key, row)
