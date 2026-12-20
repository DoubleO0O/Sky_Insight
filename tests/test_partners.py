"""The optional desktop link never grants process control or trusts a stale target."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from partners import Refused, exchange, providers, verified_members

GENERATION = "1" * 32
WINDOW = ("win-5", "org.example.View", 1, 2, "card-10", False, 451, 2345)


class Peer:
    def __init__(self):
        self.identity = ("boot", "2" * 32, ":1.8", 10, 20)
        self.hello = (1, GENERATION, 10, 20, ["windows", "locate"])
        self.rows = [WINDOW]
        self.actions = []
        self.after_list = None

    def check(self):
        return self.identity

    def call(self, method, signature, args, reply):
        if method == "GetCapabilities":
            return self.hello
        if method.startswith("List"):
            if self.after_list:
                self.after_list()
            return (self.rows,)
        self.actions.append((method, signature, args))
        return (True,)


def request(peer, kind="mirror"):
    result = exchange(peer, kind)
    assert not peer.actions
    return {"session": result["session"], "at_ms": result["at_ms"], "item": result["items"][0]}


class PartnerTests(unittest.TestCase):
    def setUp(self):
        self.peer = Peer()

    def test_read_only_discovery_and_one_explicit_hidden_window_navigation(self):
        held = request(self.peer)
        self.assertFalse(held["item"]["visible"])
        self.assertEqual(held["item"]["slot"], 2)
        with patch("partners.live_member", return_value=True):
            result = exchange(self.peer, "mirror", held)
        self.assertTrue(result["opened"])
        self.assertEqual(self.peer.actions, [("LocateWindow", "(ss)", (GENERATION, "win-5"))])

    def test_unique_process_members_are_not_multiplied_by_windows(self):
        self.peer.rows += [("win-6", *WINDOW[1:5], True, 451, 2345)]
        rows = exchange(self.peer, "mirror")["items"]
        frame = {
            "boot": "boot",
            "processes": [
                {"pid": 451, "start": 2345, "cpu": 12.5, "uid": 1000},
                {"pid": 777, "start": 7777, "cpu": 20, "uid": 1000},
            ],
        }
        unique, shared = verified_members(rows, "boot", frame, 1000)
        self.assertEqual(sum(task["cpu"] for task in unique.values()), 12.5)
        self.assertEqual(shared, {(451, 2345)})
        for change in (
            {"boot": "next"},
            {"processes": []},
            {"processes": [dict(frame["processes"][0], start=999)]},
            {"processes": [dict(frame["processes"][0], uid=2)]},
        ):
            self.assertEqual(verified_members(rows, "boot", dict(frame, **change), 1000), ({}, set()))

    def test_changed_session_and_expired_selection_cannot_be_forwarded(self):
        held = request(self.peer)
        for index, replacement in enumerate(("next", "4" * 32, ":1.9", 11, 28)):
            peer = Peer()
            changed = list(peer.identity)
            changed[index] = replacement
            peer.identity = tuple(changed)
            with self.subTest(index=index), self.assertRaises(Refused):
                exchange(peer, "mirror", held)
            self.assertFalse(peer.actions)
        for delta in (-60_000, 60_000):
            with self.assertRaises(Refused):
                exchange(self.peer, "mirror", dict(held, at_ms=held["at_ms"] + delta))
        self.assertFalse(self.peer.actions)

    def test_recheck_after_list_blocks_owner_swap_and_reused_window_or_pid(self):
        held = request(self.peer)
        for field, replacement in ((0, "other"), (4, "next"), (7, 2346)):
            row = list(WINDOW)
            row[field] = replacement
            self.peer.rows = [tuple(row)]
            with self.assertRaises(Refused):
                exchange(self.peer, "mirror", held)
        self.peer.rows = [WINDOW]
        with patch("partners.live_member", return_value=False), self.assertRaises(Refused):
            exchange(self.peer, "mirror", held)
        self.peer.after_list = lambda: setattr(self.peer, "identity", ("boot", "2" * 32, ":1.9", 10, 20))
        with patch("partners.live_member", return_value=True), self.assertRaises(Refused):
            exchange(self.peer, "mirror", held)
        self.assertFalse(self.peer.actions)

    def test_bad_versions_foreign_display_and_unknown_ability_fail_closed(self):
        held = request(self.peer)
        for version, generation, device, inode, flags in (
            (2, GENERATION, 10, 20, ["windows", "locate"]),
            (1, "2" * 32, 10, 20, ["windows", "locate"]),
            (1, GENERATION, 10, 21, ["windows", "locate"]),
            (1, GENERATION, 10, 20, ["windows", "unknown"]),
            (1, GENERATION, 10, 20, ["locate"]),
        ):
            self.peer.hello = (version, generation, device, inode, flags)
            with self.assertRaises(Refused):
                exchange(self.peer, "mirror", held)
        self.assertFalse(self.peer.actions)
        with self.assertRaises(Refused):
            exchange(self.peer, "other")

    def test_invalid_or_excessive_records_are_rejected_as_a_whole(self):
        rows = [[WINDOW, WINDOW], [WINDOW] * 513]
        for index, value in (
            (0, ""),
            (1, "view\nspoof"),
            (1, "a" * 129),
            (2, -1),
            (3, 5),
            (4, "../../private"),
            (5, 1),
            (6, True),
            (6, 0),
            (7, -1),
        ):
            row = list(WINDOW)
            row[index] = value
            rows.append([tuple(row)])
        for items in rows:
            self.peer.rows = items
            with self.assertRaises(Refused):
                exchange(self.peer, "mirror")
        self.assertFalse(self.peer.actions)

    def test_module_inventory_navigation_does_not_accept_arbitrary_commands(self):
        self.peer.hello = (1, GENERATION, 10, 20, ["modules", "manage"])
        self.peer.rows = [("raster", "0.1.0-13", "system", "active")]
        held = request(self.peer, "modules")
        self.assertTrue(exchange(self.peer, "modules", held)["opened"])
        self.assertEqual(self.peer.actions, [("ShowModule", "(ss)", (GENERATION, "raster"))])
        self.peer.rows = [("raster", "0.1.0-13", "https://example.invalid", "active")]
        with self.assertRaises(Refused):
            exchange(self.peer, "modules")
        self.assertEqual(len(self.peer.actions), 1)

    def test_task_progress_belongs_to_a_session_and_an_explicit_process(self):
        self.peer.hello = (1, GENERATION, 10, 20, ["tasks"])
        for kind in ("gallery", "harbor"):
            self.peer.rows = [("job-1", "export", 451, 2345, 2, 8)]
            held = request(self.peer, kind)
            self.assertEqual(held["item"]["done"], 2)
            self.assertEqual(held["item"]["total"], 8)
            with self.assertRaises(Refused):
                exchange(self.peer, kind, held)
            self.peer.rows = [("job-1", "export", 451, 2345, 12, 8)]
            with self.assertRaises(Refused):
                exchange(self.peer, kind)
        self.assertFalse(self.peer.actions)
        self.assertEqual(set(providers()), {"mirror", "harbor", "gallery", "modules"})
