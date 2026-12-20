import csv
import io
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import Timeline
from report import Report, preview, write_new
from test_history import sample


def data():
    line = Timeline()
    for i, value in ((1, 0), (2, 94.5), (3, None), (5, 22)):
        frame = sample(i, value, start=21 if i != 5 else 22)
        frame["processes"][0].update(
            name="=UNTRUSTED 私人文件", uid=1234, scope="/app.slice/app-private-name-28.scope"
        )
        line.append(frame)
    return tuple(line.points)


class ReportTests(unittest.TestCase):
    def test_cpu_clock_warning_does_not_taint_task_percentages_or_other_metrics(self):
        frame = sample(2, 82)
        frame["cpu"] = {"busy": None, "iowait": None, "elapsed_ticks": 274, "expected_ticks": 400.0}
        point = Timeline().append(frame)
        doc = Report([point], ("cpu", "memory"), task=point.tasks[0].key(point.boot))
        sample_row = json.loads(b"".join(doc.chunks("json")))["samples"][0]
        self.assertEqual(sample_row["cpu_ticks"], {"observed": 274, "expected": 400.0})
        self.assertEqual(sample_row["missing"], ["cpu"])
        self.assertEqual(sample_row["members"][0]["values"]["cpu"], 82)
        csv_data = b"".join(doc.chunks("csv")).decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(csv_data)))
        self.assertIn("计时异常", rows[0]["status"])
        self.assertEqual([r["status"] for r in rows[1:]], ["有效"] * 3)
        self.assertIn("计时异常", b"".join(doc.chunks("txt")).decode())
        self.assertNotIn("cpu_ticks", Report([point], ("memory",)).sample(point))

    def test_sensor_peak_time_and_unit_are_independent_of_the_display_tick(self):
        p = data()[0]
        at = p.wall_ms - 4000
        first = replace(p, sensor_ms=at, cpu_mhz=1350, cpu_temp=-5.0)
        doc = Report([first], ("cpu_mhz", "cpu_temp", "swap_in"))
        report = json.loads(b"".join(doc.chunks("json")))
        self.assertEqual(report["peaks"]["cpu_mhz"], {"value": 1350, "wall_ms": at})
        self.assertEqual(report["samples"][0]["sensor_ms"], at)
        self.assertEqual(report["samples"][0]["wall_ms"], p.wall_ms)
        self.assertEqual(report["samples"][0]["missing"], ["swap_in"])
        rows = list(csv.DictReader(io.StringIO(b"".join(doc.chunks("csv")).decode("utf-8-sig"))))
        self.assertEqual([r["unit"] for r in rows], ["MHz", "°C", "B/s"])
        self.assertEqual([r["sensor_ms"] for r in rows], [str(at), str(at), ""])

    def test_exact_range_metrics_roundtrip_and_missing_are_preserved(self):
        points = data()[1:]
        doc = Report(points, ("cpu", "net_up"))
        records = json.loads(b"".join(doc.chunks("json")))
        self.assertEqual(len(records["samples"]), 3)
        self.assertEqual(records["metrics"]["net_up"]["unit"], "B/s")
        self.assertEqual(records["samples"][0]["values"], {"cpu": 94.5, "net_up": None})
        self.assertEqual(records["samples"][1]["missing"], ["cpu", "net_up"])
        self.assertIn("丢样", records["samples"][2]["gap"])
        self.assertEqual(records["peaks"]["cpu"], {"value": 94.5, "wall_ms": points[0].wall_ms})
        self.assertIsNone(records["peaks"]["net_up"])

    def test_csv_peak_zero_and_missing_survive(self):
        points = data()
        rows = list(
            csv.DictReader(
                io.StringIO(b"".join(Report(points, ("cpu",)).chunks("csv")).decode("utf-8-sig"))
            )
        )
        self.assertEqual([r["value"] for r in rows], ["0", "94.5", "", "22"])
        self.assertEqual(rows[2]["status"], "缺测")
        self.assertEqual(rows[0]["unit"], "%")
        self.assertEqual(int(rows[1]["wall_ms"]), points[1].wall_ms)
        self.assertEqual(max(float(r["value"]) for r in rows if r["value"]), 94.5)

    def test_task_identity_filter_does_not_follow_reused_pid(self):
        points = data()
        key = points[0].tasks[0].key(points[0].boot)
        doc = Report(points, ("cpu", "memory"), task=key)
        result = json.loads(b"".join(doc.chunks("json")))
        rows = result["samples"]
        self.assertEqual(rows[0]["members"][0]["values"], {"cpu": 0, "rss": 1000})
        self.assertEqual(rows[-1]["members"], [])
        self.assertIn("未保留", rows[-1]["coverage"])

    def test_scope_filter_keeps_members_separate_without_adding_rss(self):
        line = Timeline()
        frame = sample(1)
        proc = frame["processes"][0]
        proc.update(scope="/app.slice/app-org.example.View-9.scope", uid=1000)
        frame["processes"] += [dict(proc, pid=11), dict(proc, pid=21, scope=None)]
        point = line.append(frame)
        group = point.tasks[0].application
        self.assertTrue(group)
        result = json.loads(b"".join(Report([point], ("memory",), application=group).chunks("json")))
        rows = result["samples"][0]["members"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({entry["alias"] for entry in rows}), 2)

    def test_no_identifying_data_or_untrusted_formulas_in_any_text_output(self):
        points = data()
        points = (replace(points[0], gap="=UNTRUSTED 私人文件"), *points[1:])
        key = points[0].tasks[0].key("demo")
        for kind in ("txt", "csv", "json"):
            doc = Report(points, ("cpu", "disk_write"), task=key)
            text = b"".join(doc.chunks(kind)).decode("utf-8")
            for secret in ("=UNTRUSTED", "私人文件", "private-name", "demo", "app.slice", "1234.scope"):
                self.assertNotIn(secret, text)

    def test_chinese_summary_has_timestamp_unit_peak_and_coverage(self):
        doc = Report(data(), ("cpu", "disk_write"))
        text = b"".join(doc.chunks("txt")).decode()
        self.assertIn("94.5%", text)
        self.assertIn("缺测", text)
        self.assertIn("磁盘写入", text)
        self.assertIn("UTC", text)

    def test_no_invalid_selection(self):
        for points, metrics in (((), ("cpu",)), (data(), ()), (data(), ("secret",))):
            with self.assertRaises(ValueError):
                Report(points, metrics)

    def test_previews_are_bound_to_exact_bytes_and_save_is_private(self):
        doc = Report(data(), ("cpu",))
        for kind in ("json", "csv", "txt"):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / ("output." + kind)
                rendering = preview(doc, kind)
                self.assertFalse(path.exists())
                write_new(path, doc, kind, rendering["sha256"])
                self.assertEqual(path.read_bytes(), b"".join(doc.chunks(kind)))
                if os.stat(folder).st_mode & 0o077 == 0:
                    self.assertEqual(path.stat().st_mode & 0o077, 0)
                with self.assertRaises(FileExistsError):
                    write_new(path, doc, kind, rendering["sha256"])

    def test_mismatch_or_symlink_never_changes_existing_data(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            original = Path(folder) / "original"
            original.write_text("keep")
            link = Path(folder) / "link"
            link.symlink_to(original)
            with self.assertRaises(FileExistsError):
                write_new(link, doc, "csv", preview(doc, "csv")["sha256"])
            with self.assertRaises(ValueError):
                write_new(Path(folder) / "new", doc, "csv", "stale")
            self.assertEqual(original.read_text(), "keep")
            self.assertEqual(sorted(f.name for f in Path(folder).iterdir()), ["link", "original"])

    def test_replaced_staging_name_cannot_publish_or_delete_someone_elses_bytes(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.txt"
            staged = []
            sync = os.fsync

            def replace_name(fd):
                sync(fd)
                temp = Path(os.readlink(f"/proc/self/fd/{fd}"))
                temp.rename(temp.with_name("original"))
                temp.write_bytes(b"unrelated")
                staged.append(temp)

            with (
                patch.object(os, "O_TMPFILE", 0, create=True),
                patch.object(os, "fsync", replace_name),
                self.assertRaises(OSError),
            ):
                write_new(path, doc, "txt", preview(doc, "txt")["sha256"])
            self.assertFalse(path.exists())
            self.assertEqual(len(staged), 1)
            self.assertEqual(staged[0].read_bytes(), b"unrelated")

    def test_write_back_must_match_the_approved_bytes(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.json"
            sync = os.fsync

            def corrupt(fd):
                sync(fd)
                os.pwrite(fd, b"!", 0)

            with patch.object(os, "fsync", corrupt), self.assertRaises(ValueError):
                write_new(path, doc, "json", preview(doc, "json")["sha256"])
            self.assertFalse(path.exists())
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_lost_private_mode_prevents_publication(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.txt"
            with (
                patch.object(os, "fsync", lambda fd: os.fchmod(fd, 0o644)),
                self.assertRaises(PermissionError),
            ):
                write_new(path, doc, "txt", preview(doc, "txt")["sha256"])
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_last_instant_name_swap_publishes_only_the_open_file(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.csv"
            link = os.link
            replaced = []

            def swap_and_link(source, *args, **kwargs):
                temp = Path(os.readlink(source))
                temp.rename(temp.with_name("moved"))
                temp.write_bytes(b"other writer")
                replaced.append(temp)
                return link(source, *args, **kwargs)

            with patch.object(os, "O_TMPFILE", 0, create=True), patch.object(os, "link", swap_and_link):
                write_new(path, doc, "csv", preview(doc, "csv")["sha256"])
            self.assertEqual(len(replaced), 1)
            self.assertEqual(replaced[0].read_bytes(), b"other writer")
            self.assertEqual(path.read_bytes(), b"".join(doc.chunks("csv")))

    def test_destination_directory_replacement_is_detected(self):
        doc = Report(data(), ("cpu",))
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder) / "selected"
            parent.mkdir()
            moved = parent.with_name("moved")
            path = parent / "report.csv"
            sync = os.fsync

            def swap(fd):
                sync(fd)
                parent.rename(moved)
                parent.mkdir()

            with patch.object(os, "fsync", swap), self.assertRaises(OSError):
                write_new(path, doc, "csv", preview(doc, "csv")["sha256"])
            self.assertEqual(list(parent.iterdir()), [])
            # Some shared filesystems disallow renaming an open directory.
            if moved.exists():
                self.assertEqual(list(moved.iterdir()), [])
