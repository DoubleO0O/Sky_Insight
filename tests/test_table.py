import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from model import ProcessTable, item_cpu, size


def proc(pid, cpu, start=10, name="worker"):
    return {"pid": pid, "name": name, "cpu": cpu, "rss": 4096, "start": start, "threads": 1,
            "parent": 1, "nice": 0, "virtual_bytes": 8192, "uid": 1000, "state": "R"}


def frame(sequence, *rows, boot="session"):
    return {"boot": boot, "sequence": sequence, "cpu": None, "memory": None,
            "processes": list(rows), "cores": {"cpu0": None}}


class TableTests(unittest.TestCase):
    def setUp(self):
        self.t = ProcessTable()
        self.t.accept(frame(1, proc(10, 3), proc(20, 5)))
        self.t.select(0)

    def test_order_pause_keeps_position_but_refreshes_cpu_and_appends(self):
        self.t.hold_order = True
        self.t.accept(frame(2, proc(20, 1), proc(10, 60), proc(30, 80)))
        self.assertEqual([(p["pid"], p["cpu"]) for p in self.t.rows], [(20, 1), (10, 60), (30, 80)])

    def test_live_trace_breaks_on_a_skipped_sample_and_after_suspend(self):
        for seq, extra in ((3, {}), (4, {"suspended_ms": 60000})):
            value = dict(frame(seq, proc(10, 5)), cpu={"busy": 5},
                         memory={"used": 40, "total": 80}, **extra)
            self.t.accept(value)
            self.assertEqual(list(self.t.trace)[-2:], [(None, None), (5, 50)])

    def test_recycled_pid_appears_separately_and_old_identity_exits(self):
        self.t.hold_order = True
        self.t.accept(frame(2, proc(20, 7, 11), proc(10, 0)))
        self.assertTrue(self.t.rows[0]["exited"])
        self.assertEqual(self.t.selected, ("session", 20, 10))
        self.assertEqual(self.t.rows[-1]["start"], 11)

    def test_resorting_preserves_selection(self):
        self.t.accept(frame(2, proc(20, 1), proc(10, 4)))
        self.assertEqual(self.t.order.index(self.t.selected), 1)

    def test_frozen_table_does_not_consume_a_new_frame_until_single_step(self):
        self.t.freeze(True)
        first = copy.deepcopy(self.t.frame)
        self.t.accept(frame(2, proc(20, 1)))
        self.assertEqual(self.t.frame, first)
        self.t.request_step()
        self.assertTrue(self.t.accept(frame(3, proc(20, 80))))
        self.assertFalse(self.t.accept(frame(4, proc(20, 0))))
        self.assertEqual(self.t.selection()["cpu"], 80)
        self.t.freeze(False)
        self.assertEqual(self.t.selection()["cpu"], 0)

    def test_new_boot_invalidates_pins_and_lock(self):
        self.t.toggle_pin()
        self.t.toggle_lock()
        self.t.accept(frame(2, proc(20, 8), boot="other"))
        self.assertEqual((self.t.pins, self.t.locked, self.t.selected), (set(), None, None))

    def test_manual_recovery_while_frozen_shows_one_new_baseline(self):
        self.t.accept(frame(345, proc(20, 85)))
        self.t.freeze(True)
        self.t.request_step(restarting=True)
        self.assertTrue(self.t.accept(frame(1, proc(20, None))))
        self.assertFalse(self.t.accept(frame(2, proc(20, 2))))
        self.assertIsNone(self.t.selection()["cpu"])

    def test_lock_retains_row_without_pausing_other_rows(self):
        self.t.toggle_lock()
        self.t.accept(frame(2, proc(10, 40), proc(20, 1), proc(30, 80)))
        self.assertEqual([p["pid"] for p in self.t.rows], [20, 30, 10])

    def test_search_is_case_insensitive_and_does_not_merge_names(self):
        self.t.query = "WoRk"
        self.t.rebuild()
        self.assertEqual(len(self.t.rows), 2)
        self.t.query = "20"
        self.t.rebuild()
        self.assertEqual([p["pid"] for p in self.t.rows], [20])

    def test_missing_cpu_sorts_below_real_zero(self):
        self.t.accept(frame(2, proc(1, None), proc(2, 0)))
        self.assertEqual(self.t.rows[0]["pid"], 2)

    def test_units_are_explicit(self):
        self.assertEqual(size(1024), "1.0 KiB")
        self.assertEqual(size(1_000_000, False), "1.0 MB")
        self.assertEqual(size(None), "—")
        self.assertEqual(item_cpu(proc(1, 100), 4, True), 25)

    def test_pin_and_unpin_exit_can_be_released(self):
        self.t.toggle_pin()
        self.t.accept(frame(2, proc(10, 1)))
        self.assertTrue(self.t.selection()["exited"])
        self.t.toggle_pin()
        self.t.select(None)
        self.t.rebuild()
        self.assertEqual(len(self.t.rows), 1)
