import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from model import ProcessTable, cpu_caption, item_cpu, size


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

    def test_latest_identities_follow_reuse_and_reboot_while_rows_are_frozen(self):
        self.assertFalse(ProcessTable().latest_processes())
        self.assertIs(self.t.latest_processes(), self.t.live)
        self.t.freeze(True)
        self.t.accept(frame(2, proc(20, 7, start=13), proc(30, 1)))
        self.assertEqual(set(self.t.latest_processes()), {("session", 20, 13), ("session", 30, 10)})
        self.assertIn(("session", 20, 10), self.t.live)
        self.t.accept(frame(1, proc(20, 7), boot="second"))
        self.assertEqual(set(self.t.latest_processes()), {("second", 20, 10)})
        self.t.freeze(False)
        self.assertIs(self.t.latest_processes(), self.t.live)

    def test_overview_uses_live_snapshot_and_display_units_during_a_frozen_search(self):
        self.t.query = "pid:20"
        self.t.freeze(True)
        self.t.normalized = True
        self.t.accept(dict(frame(2, proc(3, 80), proc(9, 120), proc(7, None)), window_cores=4))
        rows = self.t.leaders("cpu")
        self.assertEqual([(key, value) for key, _, value in rows],
                         [(("session", 9, 10), 30), (("session", 3, 10), 20)])
        self.assertEqual([p["pid"] for _, p, _ in self.t.leaders("rss")], [3, 7, 9])
        self.assertEqual(self.t.frame["sequence"], 1)
        self.assertEqual(self.t.selected, ("session", 20, 10))

    def test_overview_never_substitutes_a_reused_pid_or_an_unknown_cpu_denominator(self):
        row = self.t.leaders("cpu")[0]
        self.t.accept(frame(2, proc(20, 60, start=11), proc(10, 0)))
        self.assertNotEqual(row[0], self.t.leaders("cpu")[0][0])
        self.t.normalized = True
        self.assertEqual(self.t.leaders("cpu"), [])
        self.t.normalized = False
        self.assertEqual([v for _, _, v in self.t.leaders("cpu")], [60, 0])

    def test_held_overview_order_tracks_values_and_departures_even_if_the_table_is_frozen(self):
        held = [key for key, _, _ in self.t.leaders("cpu")] + [None]
        self.t.freeze(True)
        self.t.accept(frame(2, proc(20, 88, start=70), proc(10, 27), proc(8, 91)))
        results = self.t.leaders("cpu", held=held)
        self.assertEqual([key for key, _, _ in results], held)
        self.assertIsNone(results[0][1])
        self.assertEqual([value for _, _, value in results], [None, 27, None])
        self.t.accept(frame(1, proc(10, 99), boot="second"))
        self.assertTrue(all(p is None for _, p, _ in self.t.leaders("rss", held=held)))

    def test_overview_tie_break_and_top_five_are_independent_of_process_pins(self):
        self.t.toggle_pin()
        self.t.accept(frame(2, proc(20, 1), *(proc(pid, 2) for pid in reversed(range(2, 9)))))
        self.assertEqual(self.t.order[0][1], 20)
        self.assertEqual([key[1] for key, _, _ in self.t.leaders("cpu")], [2, 3, 4, 5, 6])

    def test_paused_churn_bounds_departures_without_replacing_selected_or_pinned_rows(self):
        self.t.toggle_pin()
        self.t.select(1)
        self.t.toggle_lock()
        self.t.hold_order = True
        for seq in range(2, 37):
            self.t.accept(frame(seq, *(proc(pid, 1, seq) for pid in range(100, 356))))
        self.assertEqual(self.t.order[:2], [("session", 20, 10), ("session", 10, 10)])
        self.assertEqual(self.t.locked, self.t.selected)
        self.assertTrue(self.t.selection()["exited"])
        self.assertEqual(len(self.t.live), 256)
        self.assertLessEqual(len(self.t.rows), 2 + 1024 + 256)
        self.assertEqual(self.t.retired_pruned, 34 * 256 - 1024)
        self.assertEqual(self.t.rows[-1]["start"], 36)
        self.t.hold_order = False
        self.t.rebuild()
        self.assertEqual((len(self.t.rows), self.t.retired_pruned), (258, 0))

    def test_filtered_out_pin_and_selection_still_show_exit_when_filter_is_cleared(self):
        self.t.toggle_pin()
        self.t.select(1)
        self.t.query = "invisible"
        self.t.rebuild()
        self.assertEqual(self.t.rows, [])
        self.t.accept(frame(2, proc(10, 7, 11)))
        self.t.query = ""
        self.t.rebuild()
        self.assertEqual(len(self.t.order), 3)
        self.assertTrue(self.t.selection()["exited"])
        self.assertEqual(self.t.rows[0]["pid"], 20)
        self.assertTrue(self.t.rows[0]["exited"])
        self.assertIn(("session", 10, 11), self.t.live)

    def test_excess_exits_keep_an_anchor_surrounded_by_high_turnover(self):
        self.t.accept(frame(2, *(proc(pid, 5) for pid in range(100, 1500))))
        self.t.select(900)
        self.t.toggle_lock()
        anchor = self.t.selected
        self.t.hold_order = True
        for seq in range(3, 8):
            self.t.accept(frame(seq, proc(anchor[1], 4), *(proc(pid, 2, seq) for pid in range(1500, 2200))))
            self.assertEqual(self.t.order[900], anchor)
        self.assertLessEqual(len(self.t.rows), 1024 + 701)
        self.t.accept(frame(1, proc(8, 1), boot="rebooted"))
        self.assertEqual(self.t.retired_pruned, 0)
        self.assertEqual(len(self.t.rows), 1)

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

    def test_exit_replaces_live_state_in_filters_even_after_pid_reuse(self):
        self.t.hold_order = True
        self.t.accept(frame(2, proc(20, 7, 11), proc(10, 0)))
        for query, start in (("state:R", 11), ("state:运行", 11), ("state:已退出", 10), ("state:X", 10)):
            with self.subTest(query=query):
                self.t.query = "uid:1000 pid:20 " + query
                self.t.rebuild()
                self.assertEqual(self.t.order, [("session", 20, start)])
                self.assertEqual(self.t.selected, ("session", 20, 10))

    def test_state_codes_preserve_kernel_distinction_between_stops(self):
        self.t.accept(frame(2, dict(proc(20, 0), state="T"), dict(proc(10, 0), state="t")))
        for value, pid in (("T", 20), ("已暂停", 20), ("t", 10), ("跟踪停止", 10)):
            with self.subTest(value=value):
                self.t.query = "STATE:" + value
                self.t.rebuild()
                self.assertEqual([row["pid"] for row in self.t.rows], [pid])

    def test_retired_row_never_displays_or_ranks_by_stale_resources(self):
        for view in ("tasks", "apps", "tree"):
            table = ProcessTable()
            before = frame(1, dict(proc(20, 80), threads=12, rss=900000, nice=14))
            snapshot = copy.deepcopy(before)
            table.accept(before)
            table.select(0)
            table.accept(frame(2, proc(33, 0)))
            table.set_view(view)
            for sort in ("cpu", "rss", "threads"):
                with self.subTest(view=view, sort=sort):
                    table.sort = sort
                    table.rebuild()
                    self.assertEqual(table.order[-1], ("session", 20, 10))
                    row = table.fields(1)
                    self.assertEqual(row[1:], ("20", "已退出", "—", "—", "—", "1000", "—", "—", "—"))
            self.assertEqual(before, snapshot)

    def test_retired_row_only_allows_removing_an_existing_pin_or_lock(self):
        self.t.toggle_pin()
        self.t.toggle_lock()
        self.t.accept(frame(2, proc(10, 1)))
        self.assertEqual(self.t.locked, self.t.selected)
        self.assertIn(self.t.selected, self.t.pins)
        for _ in range(2):
            self.t.toggle_lock()
            self.t.toggle_pin()
            self.assertIsNone(self.t.locked)
            self.assertNotIn(self.t.selected, self.t.pins)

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

    def test_cpu_capacity_is_from_the_measured_window_even_after_frozen_frames(self):
        task = dict(proc(17, 320), scope="/app.slice/app-org.example.Work-1.scope")
        changed = dict(frame(10, task), cores={f"cpu{i}": None for i in range(3)},
                       window_ms=1000, window_cores=None)
        self.t.freeze(True)
        self.t.accept(changed)
        self.t.freeze(False)
        with self.subTest("explanation"):
            self.assertIn("逻辑 CPU", cpu_caption(changed))
        for view in ("tasks", "apps", "tree"):
            with self.subTest(view=view):
                self.t.set_view(view)
                self.t.normalized = True
                self.assertTrue(self.t.rows)
                self.assertEqual([self.t.fields(i)[3] for i in range(len(self.t.rows))],
                                 ["—"] * len(self.t.rows))
                self.t.normalized = False
                self.assertEqual(self.t.fields(0)[3], "320.0%")
        self.t.normalized = True
        self.t.accept(dict(changed, sequence=11, window_cores=3, processes=[dict(task, cpu=96)]))
        self.assertEqual(self.t.fields(0)[3], "32.0%")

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
