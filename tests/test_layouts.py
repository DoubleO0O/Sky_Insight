import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from layouts import LayoutError, LayoutFile, defaults, move, places, validate


class LayoutTests(unittest.TestCase):
    def test_responsive_layout_spans_never_hide_or_overlap_cards(self):
        data = defaults()["profiles"][0]
        data["cards"][0].update(w=2, h=2)
        data["cards"][1].update(w=2, h=1)
        for cols in (1, 2, 3, 4):
            cells = set()
            rects = places(data["cards"], cols)
            self.assertEqual(len(rects), len(data["cards"]))
            for x, y, w, h in rects:
                self.assertLessEqual(x + w, cols)
                for i in range(x, x + w):
                    for j in range(y, y + h):
                        self.assertNotIn((i, j), cells)
                        cells.add((i, j))

    def test_move_reorders_one_card_and_rejects_invalid_drops(self):
        p = defaults()["profiles"][0]
        first, second = p["cards"][:2]
        move(p, 0, 1)
        self.assertEqual(p["cards"][:2], [second, first])
        with self.assertRaises(LayoutError):
            move(p, -1, 0)

    def test_restore_independent_profiles_and_monitor_connector(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "screens.json"
            cfg = LayoutFile(path)
            data = cfg.load()
            self.assertFalse(path.exists())
            data["profiles"][1]["monitor"] = "DP-2"
            data["profiles"][1]["cards"][1]["view"] = "number"
            data["profiles"][1].update(name="小屏", opacity=75, refresh=5)
            data["restore"] = True
            data["windows"] = [[1, "fullscreen"], [0, "mini"]]
            cfg.save(data)
            self.assertEqual(LayoutFile(path).load(), data)
            self.assertNotEqual(data["profiles"][0]["name"], "小屏")

    def test_invalid_settings_are_not_replaced_or_used_as_css(self):
        for attr, value in (("metric", "shell"), ("colour", "red; opacity:0"),
                            ("w", -20), ("h", 999), ("view", "raw")):
            data = defaults()
            data["profiles"][0]["cards"][0][attr] = value
            with self.assertRaises(LayoutError):
                validate(data)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "screens.json"
            path.write_bytes(b"{broken")
            cfg = LayoutFile(path)
            with self.assertRaises(LayoutError):
                cfg.load()
            with self.assertRaises(LayoutError):
                cfg.save(defaults())
            self.assertEqual(path.read_bytes(), b"{broken")

    def test_parallel_edit_and_symlink_leave_other_content_intact(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "screens.json"
            cfg = LayoutFile(path)
            data = cfg.load()
            path.write_text(json.dumps(data))
            with self.assertRaises(LayoutError):
                cfg.save(data)
            link = path.with_name("linked.json")
            link.symlink_to(path)
            with self.assertRaises(LayoutError):
                LayoutFile(link).load()

    def test_identical_replacement_does_not_inherit_permission_to_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "screens.json"
            cfg = LayoutFile(path)
            data = cfg.load()
            cfg.save(data)
            expected = path.read_bytes()
            editor = path.with_name("copy")
            editor.write_bytes(expected)
            editor.replace(path)
            data["restore"] = not data["restore"]
            with self.assertRaises(LayoutError):
                cfg.save(data)
            self.assertEqual(path.read_bytes(), expected)

    def test_invalid_window_references_and_duplicate_profiles_do_not_load(self):
        for key, bad in (("version", True), ("version", 1.0), ("windows", [{"0": "window"}]),
                         ("windows", [[True, "window"]]), ("windows", [[0, "unknown"]])):
            with self.subTest(key=key, bad=bad), self.assertRaises(LayoutError):
                validate({**defaults(), key: bad})
        cfg = defaults()
        cfg["windows"] = [[99, "fullscreen"]]
        with self.assertRaises(LayoutError):
            validate(cfg)
        cfg = defaults()
        cfg["profiles"][1]["name"] = cfg["profiles"][0]["name"]
        with self.assertRaises(LayoutError):
            validate(cfg)
