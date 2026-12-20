import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from layouts import LayoutError
from preferences import COLUMNS, storage, validate


def choices():
    return {
        "version": 1,
        "dark": True,
        "normalized": True,
        "bits": False,
        "binary": False,
        "columns": [[key, key != "uid", 110] for key in COLUMNS],
    }


class DisplayPreferencesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        override = patch.dict(os.environ, XDG_CONFIG_HOME=folder.name)
        override.start()
        self.addCleanup(override.stop)
        self.path = Path(folder.name) / "sky-insight" / "display.json"

    def test_reading_defaults_creates_no_files(self):
        self.assertIsNone(storage().load())
        self.assertFalse(self.path.parent.exists())

    def test_roundtrip_retains_reordered_and_hidden_columns(self):
        data = choices()
        data["columns"].reverse()
        profile = storage()
        profile.load()
        profile.save(data)
        self.assertEqual(storage().load(), data)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_only_display_values_are_accepted(self):
        for name, value in (
            ("version", True),
            ("version", 2),
            ("dark", 1),
            ("normalized", "true"),
            ("binary", None),
            ("bits", []),
            ("probe", "full"),
            ("login", True),
            ("pins", []),
            ("search", "private"),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(LayoutError):
                validate({**choices(), name: value})

    def test_rejects_ambiguous_or_unusable_column_layout(self):
        for bad in (
            ["name", False, 100],
            ["pid", True, 100],
            ["unknown", True, 100],
            ["name", True],
            [[], True, 100],
            ["name", 1, 100],
            ["name", True, False],
            ["name", True, -1],
            ["name", True, 0],
            ["name", True, 4097],
        ):
            with self.subTest(bad=bad), self.assertRaises(LayoutError):
                data = choices()
                data["columns"][0] = bad
                validate(data)
        with self.assertRaises(LayoutError):
            validate({**choices(), "columns": choices()["columns"][:-1]})

    def test_changed_file_is_not_overwritten_by_second_window(self):
        first, second = storage(), storage()
        first.load()
        second.load()
        first.save(choices())
        with self.assertRaises(LayoutError):
            second.save({**choices(), "dark": False})
        self.assertEqual(storage().load(), choices())

    def test_unknown_file_cannot_be_replaced_after_failed_read(self):
        self.path.parent.mkdir()
        for raw in (
            b"{",
            b"null",
            b"[]",
            b"\xff",
            b" " * (128 * 1024 + 1),
            json.dumps({"version": 3}).encode(),
        ):
            self.path.write_bytes(raw)
            profile = storage()
            with self.subTest(raw_length=len(raw)), self.assertRaises(LayoutError):
                profile.load()
            with self.assertRaises(LayoutError):
                profile.save(choices())
            self.assertEqual(self.path.read_bytes(), raw)

    def test_link_created_during_edit_is_not_followed(self):
        profile = storage()
        profile.load()
        self.path.parent.mkdir()
        other = self.path.with_name("untouched")
        other.write_bytes(b"other file")
        self.path.symlink_to(other)
        with self.assertRaises(LayoutError):
            profile.save(choices())
        self.assertEqual(other.read_bytes(), b"other file")
        self.assertTrue(self.path.is_symlink())
