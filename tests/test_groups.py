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
