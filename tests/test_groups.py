import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from groups import application_rows, tree_rows
from model import ProcessTable, identity
from test_table import frame, proc

SCOPE = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-org.example.Draw-123.scope"


def group_record(pid, cpu=12, uid=1000, scope=SCOPE, parent=1, start=10):
    return dict(proc(pid, cpu, start), uid=uid, scope=scope, parent=parent)


def build(processes):
    return {("session", p["pid"], p["start"]): p for p in processes}


class GroupTests(unittest.TestCase):
    def test_rank_applications_by_visible_totals_not_the_largest_single_process(self):
        model = ProcessTable()
        a, b = group_record(11, 60), group_record(12, 60)
        other = group_record(33, 90, scope=SCOPE.replace("Draw", "Audio"))
        unknown = group_record(22, 100, scope=None)
        model.accept(frame(1, a, b, other, unknown))
        model.set_view("apps")
        self.assertEqual([r["cpu"] for r in model.rows], [120, 60, 60, 100, 90, 90])
        model.expand_or_collapse(0)
        self.assertEqual([r["cpu"] for r in model.rows], [120, 100, 90, 90])
        model.query = "pid:12"
        model.rebuild()
        self.assertEqual((model.rows[0]["members"], model.rows[0]["cpu"]), (1, 60))

    def test_incomplete_application_cpu_follows_zero_and_pin_keeps_its_group(self):
        model = ProcessTable()
        model.accept(
            frame(1, group_record(2, 90), group_record(3, None), group_record(4, 0, scope=None))
        )
        model.set_view("apps")
        self.assertEqual(model.order[0], ("session", 4, 10))
        self.assertIsNone(model.rows[1]["cpu"])
        model.select(model.order.index(("session", 3, 10)))
        model.toggle_pin()
        self.assertTrue(model.rows[0]["group"])
        self.assertEqual([r["pid"] for r in model.rows[1:]], [3, 2, 4])
        model.expand_or_collapse(0)
        self.assertEqual(len(model.rows), 2)
        self.assertTrue(model.rows[0]["group"])

    def test_thread_and_name_sort_use_the_header_even_when_members_sort_differently(self):
        model = ProcessTable()
        a = dict(group_record(2), threads=4, name="a")
        b = dict(group_record(3), threads=4, name="b")
        other = dict(group_record(4, scope=SCOPE.replace("Draw", "Audio")), threads=7, name="c")
        model.accept(frame(1, a, b, other))
        model.sort = "threads"
        model.set_view("apps")
        self.assertEqual([r["threads"] for r in model.rows], [8, 4, 4, 7, 7])
        model.sort = "name"
        model.descending = False
        model.rebuild()
        self.assertEqual(
            [r["name"] for r in model.rows],
            ["org.example.Audio", "c", "org.example.Draw", "a", "b"],
        )

    def test_locked_member_is_not_displayed_as_a_child_of_a_different_application(self):
        model = ProcessTable()
        other = SCOPE.replace("Draw", "Audio")
        model.accept(frame(1, group_record(2, 60), group_record(3, 15, scope=other)))
        model.set_view("apps")
        model.select(1)
        model.toggle_lock()
        model.accept(frame(2, group_record(2, 10), group_record(3, 90, scope=other)))
        self.assertEqual(model.order[1], ("session", 2, 10))
        self.assertEqual(model.rows[0]["name"], "org.example.Audio")
        self.assertIn("org.example.Draw", model.fields(1)[0])
        self.assertNotIn("└", model.fields(1)[0])
        self.assertEqual(model.selection()["pid"], 2)
        model.toggle_lock()
        model.rebuild()
        self.assertEqual(model.order[-1], ("session", 2, 10))
        self.assertIn("└", model.fields(3)[0])

    def test_child_appended_during_order_pause_identifies_its_actual_parent(self):
        model = ProcessTable()
        initial = [group_record(2, 80), group_record(3, 40)]
        model.accept(frame(1, *initial))
        model.set_view("tree")
        model.hold_order = True
        model.accept(frame(2, *initial, group_record(4, 100, parent=2)))
        self.assertEqual([r["pid"] for r in model.rows], [2, 3, 4])
        self.assertIn("父 PID 2", model.fields(2)[0])
        self.assertNotIn("└", model.fields(2)[0])
        model.hold_order = False
        model.rebuild()
        self.assertEqual([r["pid"] for r in model.rows], [2, 4, 3])
        self.assertIn("└", model.fields(1)[0])

    def test_unknown_origin_is_not_a_name_based_application(self):
        records = build([group_record(2, scope=None), group_record(3, scope=None)])
        out = application_rows(records, list(records), set())
        self.assertEqual([p["pid"] for _, p in out], [2, 3])
        self.assertTrue(all(p["unattributed"] for _, p in out))

    def test_headers_do_not_claim_shared_rss_or_an_actionable_pid(self):
        records = build([group_record(2), group_record(3), group_record(4, uid=1001)])
        out = application_rows(records, list(records), set())
        groups = [p for key, p in out if p.get("group")]
        self.assertEqual(len(groups), 2)
        self.assertEqual((groups[0]["members"], groups[0]["cpu"]), (2, 24))
        self.assertNotIn("pid", groups[0])
        self.assertIsNone(groups[0]["rss"])

    def test_membership_contributes_once_and_missing_cpu_is_not_zero(self):
        rows = [group_record(2, None), group_record(3), group_record(4, scope=None)]
        result = application_rows(build(rows), list(build(rows)), set())
        self.assertIsNone(result[0][1]["cpu"])
        self.assertEqual(sorted(r["pid"] for _, r in result if not r.get("group")), [2, 3, 4])

    def test_independent_launches_with_same_display_name_do_not_merge(self):
        records = build([group_record(2), group_record(3, scope=SCOPE.replace("123", "987"))])
        out = application_rows(records, list(records), set())
        self.assertEqual(sum(1 for _, p in out if p.get("group")), 2)

    def test_tree_shows_orphans_and_does_not_trust_younger_parent(self):
        d = build(
            [
                group_record(3, parent=10, start=1),
                group_record(10, start=4),
                group_record(7, parent=10, start=5),
            ]
        )
        rows = tree_rows(d, list(d), set())
        self.assertEqual([(p["pid"], p["depth"]) for _, p in rows], [(3, 0), (10, 0), (7, 1)])

    def test_cycles_and_deep_trees_finish_without_losing_or_duplicating_processes(self):
        data = build([group_record(n, parent=n - 1) for n in range(2, 1500)])
        data[("session", 2, 10)]["parent"] = 1499
        self.assertEqual(len({key for key, _ in tree_rows(data, list(data), set())}), len(data))

    def test_collapse_retains_anchor_and_excludes_hidden_selection(self):
        model = ProcessTable()
        model.accept(frame(1, group_record(2), group_record(3)))
        model.set_view("apps")
        self.assertEqual(len(model.order), 3)
        model.select(0)
        self.assertIsNone(model.selection())
        model.expand_or_collapse(0)
        self.assertEqual(len(model.order), 1)
        model.expand_or_collapse(0)
        model.select(1)
        self.assertEqual(model.selection()["pid"], 2)
        model.set_view("tree")
        self.assertEqual(model.selected, identity(model.frame, model.selection()))

    def test_filtered_child_becomes_a_root(self):
        model = ProcessTable()
        model.accept(frame(1, group_record(2), group_record(3, parent=2)))
        model.set_view("tree")
        model.query = "3"
        model.rebuild()
        self.assertEqual([(p["pid"], p["depth"]) for p in model.rows], [(3, 0)])

    def test_query_matches_application_name_and_owner_with_state(self):
        model = ProcessTable()
        model.accept(frame(1, group_record(42), group_record(43, uid=1001)))
        model.query = "uid:1000 state:R Draw"
        model.rebuild()
        self.assertEqual([p["pid"] for p in model.rows], [42])

    def test_hold_order_with_group_exit_disables_old_target(self):
        model = ProcessTable()
        model.accept(frame(1, group_record(2), group_record(3)))
        model.set_view("apps")
        model.select(1)
        model.hold_order = True
        model.accept(frame(2, group_record(2, start=11), group_record(3)))
        self.assertTrue(model.selection()["exited"])
        self.assertEqual(model.order.index(model.selected), 1)

    def test_paused_selection_survives_an_earlier_application_header_disappearing(self):
        for locked in (False, True):
            with self.subTest(locked=locked):
                model = ProcessTable()
                first = group_record(11, 80, scope=SCOPE.replace("Draw", "Audio"))
                middle = group_record(22, 60)
                last = group_record(33, 40, scope=SCOPE.replace("Draw", "Video"))
                model.accept(frame(1, first, middle, last))
                model.set_view("apps")
                model.select(3)
                if locked:
                    model.toggle_lock()
                model.hold_order = True
                target = model.selected
                model.accept(frame(2, dict(middle, cpu=8), last, group_record(44, 95)))
                self.assertEqual(model.order[3], target)
                self.assertEqual(model.selection()["cpu"], 8)
                self.assertEqual(model.locked, target if locked else None)
                self.assertEqual(model.order[-1], ("session", 44, 10))
                self.assertTrue(model.rows[0]["exited"])
                self.assertNotIn("└", model.fields(3)[0])
                self.assertIn("org.example.Draw", model.fields(3)[0])
                self.assertEqual(len(model.order), len(set(model.order)))
                model.hold_order = False
                model.rebuild()
                self.assertEqual(model.selected, target)
                self.assertEqual(model.order.index(target), 3 if locked else 2)

    def test_paused_lock_clamps_to_the_last_row_and_never_restores_a_hidden_match(self):
        model = ProcessTable()
        first = group_record(11, 80, scope=SCOPE.replace("Draw", "Audio"))
        second = group_record(22, 60)
        model.accept(frame(1, first, second))
        model.set_view("apps")
        model.select(3)
        model.toggle_lock()
        model.hold_order = True
        model.accept(frame(2, second))
        self.assertEqual(model.order.index(model.locked), 2)
        model.query = "pid:11"
        model.rebuild()
        self.assertNotIn(model.locked, model.order)
        self.assertEqual(model.order, [("session", 11, 10)])
        model.accept(frame(3, second))
        self.assertEqual(model.order, [("session", 11, 10)])
