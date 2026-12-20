"""Inspect the native chart raster without opening a desktop window."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import cairo
import gi

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
gi.require_version("Gtk", "4.0")
from history import digest
from test_history import sample
from timeline_view import TimelineView


def render(view, width=242, height=112):
    image = cairo.ImageSurface(cairo.FORMAT_A8, width, height)
    view.draw(None, cairo.Context(image), width, height)
    return image


def row(image, y):
    start = image.get_stride() * y
    return bytes(image.get_data()[start : start + image.get_width()])


class ChartTests(unittest.TestCase):
    def setUp(self):
        # Only draw into Cairo. Do not initialize widgets on the user's display.
        self.page = page = object.__new__(TimelineView)
        page.app = SimpleNamespace(dark=False)
        page.metric = "cpu"
        page.points = [digest(sample(i, 27, offset=-2000 * i), set()) for i in range(100)]
        page.marks = [None, None]

    def viewport(self, left, cursor):
        self.page.left = left
        self.page.index = cursor
        self.page.drawing = self.page.points[left : left + 25]

    def select(self, first, last):
        self.page.marks = [
            self.page.points[i].key if i is not None else None for i in (first, last)
        ]

    def test_offscreen_selection_does_not_shade_or_change_export(self):
        for left, cursor, first, last, start in (
            (75, 99, 0, 4, 0),
            (75, 99, None, 4, 0),
            (0, 0, 99, 95, 95),
            (0, 0, 95, None, 95),
        ):
            with self.subTest(first=first, last=last):
                self.viewport(left, cursor)
                self.page.marks = [None, None]
                unmarked = bytes(render(self.page).get_data())
                self.select(first, last)
                self.assertEqual(self.page.selection(), self.page.points[start : start + 5])
                self.assertTrue(bytes(render(self.page).get_data()) == unmarked)

    def test_clipping_uses_record_order_despite_reversed_wall_clock(self):
        self.viewport(38, 50)
        # The cursor is at x=121. Read a row clear of the grid and CPU trace.
        for first, last, expected in (
            (2, 42, (True, False, False, False)),
            (56, 94, (False, False, False, True)),
            (93, 10, (True, True, True, True)),
            (42, 56, (False, True, True, False)),
        ):
            with self.subTest(first=first, last=last):
                self.select(first, last)
                line = row(render(self.page), 12)
                self.assertEqual(tuple(bool(line[x]) for x in (20, 61, 161, 210)), expected)

    def test_single_point_and_expired_marks_are_distinct(self):
        self.viewport(38, 50)
        self.select(42, 42)
        line = row(render(self.page), 12)
        self.assertTrue(line[41] and not line[35] and not line[47])
        self.assertEqual(self.page.selection(), [self.page.points[42]])
        self.page.marks[0] = ("expired", 0, 0)
        self.assertEqual(self.page.selection(), [])
        self.assertFalse(row(render(self.page), 12)[41])
