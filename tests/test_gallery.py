"""Display hints must not change the raw name used for process actions."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import digest, find_consumer, matching_consumers
from model import ProcessTable
from test_history import sample
from test_table import frame, proc


def gallery(pid, role="decoder", root=12):
    return dict(
        proc(pid, 0, 120),
        name="python3",
        uid=1000,
        gallery={"pid": root, "start": 100, "role": role},
    )


class GalleryTests(unittest.TestCase):
    def test_search_includes_the_real_worker_without_a_false_python_match(self):
        table = ProcessTable()
        table.query = "gallery"
        table.accept(frame(1, gallery(23), dict(proc(42, 99), name="python3")))
        self.assertEqual([p["pid"] for p in table.rows], [23])
        self.assertIn("解码", table.fields(0)[0])
        self.assertEqual(table.rows[0]["name"], "python3")

    def test_instances_do_not_merge_while_members_share_one_group(self):
        table = ProcessTable()
        table.set_view("apps")
        table.accept(frame(1, gallery(12, "main"), gallery(23), gallery(28, root=24)))
        groups = [row for row in table.rows if row.get("group")]
        self.assertEqual(sorted(group["members"] for group in groups), [1, 2])
        self.assertEqual({group["name"] for group in groups}, {"Sky Gallery"})

    def test_inactive_workers_remain_searchable_in_a_bounded_history(self):
        f = sample(1)
        f["processes"] = [dict(proc(i, 99), rss=999999999) for i in range(30, 50)]
        f["processes"].extend(gallery(i) for i in range(50, 100))
        point = digest(f, set())
        found = matching_consumers(point, "GaLLery")
        self.assertGreater(len(found), 0)
        self.assertLessEqual(len(found), 16)
        self.assertTrue(all(not member.pinned for member in found))
        self.assertTrue(all(member.app_name == "Sky Gallery" for member in found))
        self.assertEqual(find_consumer([point, digest(sample(2), set())], "解码"), point)

    def test_consumer_search_respects_exact_pid_and_wraps_to_the_previous_match(self):
        a, b, c = (digest(sample(i), set()) for i in (1, 2, 3))
        self.assertEqual(find_consumer([a, b, c], "8", c.key), b)
        self.assertEqual(find_consumer([a, b, c], "editor", a.key), c)
        self.assertIsNone(find_consumer([a], "88"))
        self.assertIsNone(find_consumer([a], "  "))
