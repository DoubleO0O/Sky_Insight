"""Check the text actually drawn into redacted PNG previews, without a desktop."""

import io
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import cairo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import report_image
from history import Timeline
from report import Report, preview
from test_history import sample


class ReportImageTests(unittest.TestCase):
    def draw(self, doc):
        lines = []
        paint = report_image.PangoCairo.show_layout

        def observe(ctx, layout):
            x, y = ctx.get_current_point()
            width, height = layout.get_pixel_size()
            lines.append((layout.get_text(), x, y, width, height))
            paint(ctx, layout)

        with patch.object(report_image.PangoCairo, "show_layout", observe):
            data = preview(doc, "png")["preview"]
        image = cairo.ImageSurface.create_from_png(io.BytesIO(data))
        self.assertEqual(image.get_width(), 1200)
        for text, x, y, width, height in lines:
            self.assertLessEqual(x + width, image.get_width(), text)
            self.assertLessEqual(y + height, image.get_height(), text)
        return lines

    def test_clock_warning_survives_with_or_without_a_selected_member(self):
        frame = sample(2, 82)
        frame["cpu"] = {"busy": None, "elapsed_ticks": 274, "expected_ticks": 400.0}
        frame["processes"][0]["name"] = "private-worker"
        point = Timeline().append(frame)
        for task in (None, point.tasks[0].key(point.boot)):
            with self.subTest(task=task):
                doc = Report([point], ("cpu", "memory"), task=task)
                texts = [row[0] for row in self.draw(doc)]
                warning = next(line for line in doc.summary() if "计时异常" in line)
                self.assertEqual(texts.count(warning), 1)
                self.assertEqual([line for line in texts if "内存占用" in line], ["内存占用"])
                self.assertNotIn("private-worker", "".join(texts))
                self.assertEqual(sum(line.startswith("已记录成员") for line in texts), int(bool(task)))
                self.assertEqual(sum("82.0%" in line for line in texts), int(bool(task)))

    def test_unselected_cpu_has_no_warning_and_wide_peaks_fit_their_column(self):
        point = replace(
            Timeline().append(sample(1)), cpu=None, cpu_ticks=25, cpu_expected=400, disk_read=10**17
        )
        rows = self.draw(Report([point], ("disk_read",)))
        self.assertFalse(any("计时异常" in text for text, *_ in rows))
        (peak,) = [row for row in rows if row[0].endswith(" B/s")]
        self.assertLess(peak[1] + peak[3], 1044)

    def test_isolated_zero_samples_are_visible_and_not_joined_across_a_gap(self):
        # Inspect only the white plot between the name and the peak.
        def has_ink(image, left, right):
            pixels = image.get_data()
            for y in range(176, 248):
                offset = y * image.get_stride()
                row = pixels[offset + left * 4 : offset + right * 4]
                if min(row) < 210:
                    return True
            return False

        line = Timeline()
        first = line.append(sample(1, 0))
        last = line.append(sample(3, 0))
        self.assertTrue(last.gap)
        for points in ((first, last), (first, replace(last, cpu=None)), (first,)):
            with self.subTest(samples=len(points), last=points[-1].cpu):
                png = preview(Report(points, ("cpu",)), "png")["preview"]
                image = cairo.ImageSurface.create_from_png(io.BytesIO(png))
                self.assertEqual(has_ink(image, 280, 294), len(points) > 1)
                self.assertEqual(has_ink(image, 320, 660), len(points) == 1)
                self.assertEqual(has_ink(image, 684, 700), len(points) > 1 and points[-1].cpu is not None)
