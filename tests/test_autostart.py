import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from autostart import DesktopEntries, Refused

ENTRY = b"# preserve this\r\n[Desktop Entry]\r\nType=Application\r\nName=Notes\r\nExec=notes --open %f\r\n"


class AutostartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.user = Path(temp.name) / "user" / "autostart"
        self.system = Path(temp.name) / "system" / "autostart"
        self.system.mkdir(parents=True)
        self.user.mkdir(parents=True)
        self.file = self.user / "笔记.desktop"
        self.default = self.system / self.file.name
        self.entries = DesktopEntries([self.user, self.system], desktops={"sway"})

    def test_overrides_system_without_writing_shared_file_and_restores_absence(self):
        self.default.write_bytes(ENTRY)
        (before,) = self.entries.list()
        self.assertTrue(before["enabled"])
        disabled = self.entries.perform(before, "disable")
        self.assertFalse(disabled["enabled"])
        self.assertTrue(disabled["restore"])
        self.assertNotIn(b"Exec=notes", self.file.read_bytes())
        self.assertTrue(self.entries.perform(disabled, "restore")["enabled"])
        self.assertFalse(self.file.exists())
        self.assertEqual(self.default.read_bytes(), ENTRY)

    def test_user_entry_roundtrip_restores_comments_newlines_and_other_groups(self):
        original = (
            ENTRY
            + b"Hidden=false\r\n[Desktop Action New]\r\nHidden=false\r\nExec=notes -n\r\n"
        )
        self.file.write_bytes(original)
        self.default.write_bytes(ENTRY.replace(b"Notes", b"Other"))
        (before,) = self.entries.list()
        self.assertEqual(before["title"], "Notes")
        disabled = self.entries.perform(before, "disable")
        self.assertIn(b"[Desktop Action New]\r\nHidden=false", self.file.read_bytes())
        self.entries.perform(disabled, "restore")
        self.assertEqual(self.file.read_bytes(), original)

    def test_cannot_overwrite_a_user_edit_before_or_after_confirmation(self):
        self.file.write_bytes(ENTRY)
        (before,) = self.entries.list()
        self.file.write_bytes(ENTRY + b"Hidden=true\n")
        with self.assertRaises(Refused):
            self.entries.perform(before, "disable")
        (current,) = self.entries.list()
        changed = self.entries.perform(current, "enable")
        self.file.write_bytes(ENTRY + b"# external change\n")
        with self.assertRaises(Refused):
            self.entries.perform(changed, "restore")
        self.assertTrue(self.file.read_bytes().endswith(b"# external change\n"))

    def test_duplicate_keys_invalid_desktop_and_symlink_only_offer_read_only_status(
        self,
    ):
        self.default.write_bytes(ENTRY)
        self.file.symlink_to(self.default)
        self.assertTrue(self.entries.list()[0]["protected"])
        self.file.unlink()
        for data in (
            ENTRY + b"Hidden=true\nHidden=false\n",
            b"not a desktop file",
            b"\xff",
        ):
            self.file.write_bytes(data)
            self.assertTrue(self.entries.list()[0]["protected"])

    def test_session_and_missing_program_are_distinct_from_the_enable_switch(self):
        self.file.write_bytes(
            ENTRY + b"OnlyShowIn=GNOME;KDE;\nTryExec=sky-not-installed-demo\n"
        )
        (item,) = self.entries.list()
        self.assertTrue(item["enabled"])
        self.assertIn("桌面", item["reason"])
        self.assertIn("程序", item["reason"])

    def test_a_failure_to_replace_leaves_the_original_intact(self):
        self.file.write_bytes(ENTRY)
        (old,) = self.entries.list()
        with (
            patch.object(os, "replace", side_effect=OSError("full")),
            self.assertRaises(OSError),
        ):
            self.entries.perform(old, "disable")
        self.assertEqual(self.file.read_bytes(), ENTRY)

    def test_traversal_and_shared_file_hardlinks_are_never_modified(self):
        self.default.write_bytes(ENTRY)
        os.link(self.default, self.file)
        (item,) = self.entries.list()
        self.assertTrue(item["protected"])
        with self.assertRaises(Refused):
            self.entries.perform(dict(item, name="../outside.desktop"), "enable")
        self.assertEqual(self.default.read_bytes(), ENTRY)
