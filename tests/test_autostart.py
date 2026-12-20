import json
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

    def test_mixed_filenames_survive_json_and_keep_distinct_gui_identities(self):
        self.file.write_bytes(ENTRY)
        lookalike = self.user / "bad\ufffd.desktop"
        lookalike.write_bytes(ENTRY)
        names = ("bad\udcff.desktop", "bad\udcfe.desktop", "bad\n.desktop")
        # Simulate readdir on filesystems that cannot store arbitrary bytes.
        # Keep the ordinary entries real for the edit and restore checks.
        original = Path.iterdir

        def entries(folder):
            yield from original(folder)
            if folder == self.user:
                for name in names:
                    yield folder / name

        with patch.object(Path, "iterdir", entries):
            rows = json.loads(json.dumps(self.entries.list(), ensure_ascii=True))
        json.dumps(rows, ensure_ascii=False).encode("utf-8")
        for row in rows:
            for value in row.values():
                if isinstance(value, str):
                    self.assertTrue(value.isprintable())
        self.assertEqual(len({row["name"] for row in rows}), len(names) + 2)
        blocked = [row for row in rows if row["protected"]]
        self.assertEqual(len(blocked), len(names))
        for row in blocked:
            self.assertIn("/", row["name"])  # Cannot equal a real basename.
            self.assertIn("只读", row["reason"])
            self.assertIsNone(row["enabled"])
            self.assertFalse(row["restore"])
            for action in ("disable", "enable", "restore"):
                with self.assertRaises(Refused):
                    self.entries.perform(row, action)
        chosen = next(row for row in rows if row["name"] == lookalike.name)
        changed = self.entries.perform(chosen, "disable")
        self.assertFalse(changed["enabled"])
        self.assertEqual(self.file.read_bytes(), ENTRY)
        self.entries.perform(changed, "restore")
        self.assertEqual(lookalike.read_bytes(), ENTRY)

    def test_invalid_file_names_are_rejected_before_any_path_lookup(self):
        for name in ("bad\udcff.desktop", "bad\u202e.desktop", "bad\x7f.desktop"):
            with (
                self.subTest(name=name),
                patch.object(Path, "lstat", side_effect=AssertionError("unsafe path")),
            ):
                with self.assertRaises(Refused):
                    self.entries.locate(name)
                row = self.entries.detail(name)
                self.assertTrue(row["protected"])
                self.assertFalse(row["revision"])
                with self.assertRaises(Refused):
                    self.entries.perform(dict(row, name=name), "disable")

    def test_invisible_title_characters_cannot_reorder_the_displayed_filename(self):
        self.file.write_bytes(ENTRY.replace(b"Notes", "Notes\u202e".encode()))
        (item,) = self.entries.list()
        self.assertTrue(item["title"].isprintable())
        self.assertEqual(item["name"], self.file.name)

    def test_legitimate_unicode_spacing_preserves_the_exact_filename(self):
        entry = self.user / "天空\u3000笔记.desktop"
        entry.write_bytes(ENTRY)
        (item,) = self.entries.list()
        self.assertEqual(item["name"], entry.name)
        self.assertFalse(item["protected"])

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

    def test_non_roundtrippable_hidden_lines_are_read_only_before_confirmation(self):
        for ending in (b"\r", b"\xc2\xa0\n", b"\x0b\n"):
            with self.subTest(ending=ending):
                raw = ENTRY + b"Hidden=false" + ending
                self.file.write_bytes(raw)
                row = self.entries.list()[0]
                self.assertTrue(row["protected"])
                self.assertTrue(row["enabled"])
                self.assertIn("还原", row["reason"])
                with self.assertRaises(Refused):
                    self.entries.perform(row, "disable")
                self.assertEqual(self.file.read_bytes(), raw)

    def test_last_hidden_line_without_newline_roundtrips_exactly(self):
        raw = ENTRY + b"Hidden = true"
        self.file.write_bytes(raw)
        row = self.entries.perform(self.entries.list()[0], "enable")
        self.assertTrue(row["enabled"])
        self.assertTrue(row["restore"])
        self.entries.perform(row, "restore")
        self.assertEqual(self.file.read_bytes(), raw)

    def test_restoring_checks_the_launch_target_behind_the_override(self):
        self.default.write_bytes(ENTRY)
        disabled = self.entries.perform(self.entries.list()[0], "disable")
        mask = self.file.read_bytes()
        replacement = ENTRY.replace(b"notes --open %f", b"notes --sync")
        self.default.write_bytes(replacement)
        with self.assertRaises(Refused):
            self.entries.perform(disabled, "restore")
        self.assertEqual(self.file.read_bytes(), mask)
        self.assertEqual(self.default.read_bytes(), replacement)
        refreshed = self.entries.list()[0]
        self.assertNotIn("--sync", repr(refreshed))
        self.assertIn("系统", refreshed["reason"])
        self.assertTrue(self.entries.perform(refreshed, "restore")["enabled"])
        self.assertFalse(self.file.exists())

    def test_restoring_rechecks_xdg_precedence_even_when_two_files_match(self):
        lower = self.system.parent / "fallback"
        lower.mkdir()
        (lower / self.file.name).write_bytes(ENTRY)
        entries = DesktopEntries([self.user, self.system, lower])
        disabled = entries.perform(entries.list()[0], "disable")
        self.default.write_bytes(ENTRY)
        with self.assertRaises(Refused):
            entries.perform(disabled, "restore")
        self.assertTrue(self.file.exists())
        self.assertFalse(entries.list()[0]["enabled"])

    def test_missing_underlying_entry_cannot_be_replaced_after_preview(self):
        self.default.write_bytes(ENTRY)
        self.entries.perform(self.entries.list()[0], "disable")
        self.default.unlink()
        missing = self.entries.list()[0]
        self.assertIn("不存在", missing["reason"])
        self.default.write_bytes(ENTRY)
        with self.assertRaises(Refused):
            self.entries.perform(missing, "restore")
        self.assertTrue(self.file.exists())

    def test_equal_bytes_in_replaced_user_file_do_not_reuse_a_confirmation(self):
        self.file.write_bytes(ENTRY)
        before = self.entries.list()[0]
        replacement = self.user / "replacement"
        replacement.write_bytes(ENTRY)
        os.replace(replacement, self.file)
        with self.assertRaises(Refused):
            self.entries.perform(before, "disable")
        self.assertEqual(self.file.read_bytes(), ENTRY)

    def test_replaced_override_cannot_be_unlinked_by_a_stale_confirmation(self):
        self.default.write_bytes(ENTRY)
        disabled = self.entries.perform(self.entries.list()[0], "disable")
        mask = self.file.read_bytes()
        replacement = self.user / "replacement"
        replacement.write_bytes(mask)
        os.replace(replacement, self.file)
        with self.assertRaises(Refused):
            self.entries.perform(disabled, "restore")
        self.assertEqual(self.file.read_bytes(), mask)

    def test_unknown_or_linked_fallback_keeps_the_personal_override(self):
        self.default.write_bytes(ENTRY)
        self.entries.perform(self.entries.list()[0], "disable")
        mask = self.file.read_bytes()
        self.default.write_bytes(b"not a desktop entry")
        self.assertTrue(self.entries.list()[0]["protected"])
        self.default.unlink()
        target = self.system / "other"
        target.write_bytes(ENTRY)
        self.default.symlink_to(target)
        item = self.entries.list()[0]
        self.assertTrue(item["protected"])
        with self.assertRaises(Refused):
            self.entries.perform(item, "restore")
        self.assertEqual(self.file.read_bytes(), mask)
        self.assertEqual(target.read_bytes(), ENTRY)

    def test_system_entry_can_itself_be_disabled_while_hidden(self):
        self.default.write_bytes(ENTRY)
        self.entries.perform(self.entries.list()[0], "disable")
        self.default.write_bytes(ENTRY + b"Hidden=true\n")
        hidden = self.entries.list()[0]
        self.assertIn("设置为禁用", hidden["restore_note"])
        self.assertFalse(self.entries.perform(hidden, "restore")["enabled"])
        self.assertFalse(self.file.exists())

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
            patch("config_files.rename", side_effect=OSError("full")),
            self.assertRaises(OSError),
        ):
            self.entries.perform(old, "disable")
        self.assertEqual(self.file.read_bytes(), ENTRY)

    def test_last_check_cannot_authorize_replacing_or_removing_a_new_file(self):
        for restoring in (False, True):
            with self.subTest(restoring=restoring):
                self.file.unlink(missing_ok=True)
                self.default.write_bytes(ENTRY)
                if restoring:
                    row = self.entries.perform(self.entries.list()[0], "disable")
                else:
                    self.file.write_bytes(ENTRY)
                    row = self.entries.list()[0]
                detail = self.entries.detail
                later = ENTRY + b"# saved by an editor\n"
                calls = []

                def swap_after_inspection(
                    name, detail=detail, calls=calls, later=later
                ):
                    result = detail(name)
                    calls.append(name)
                    if len(calls) == 2:
                        incoming = self.user / "editor"
                        incoming.write_bytes(later)
                        incoming.replace(self.file)
                    return result

                with (
                    patch.object(self.entries, "detail", swap_after_inspection),
                    self.assertRaises(Refused),
                ):
                    self.entries.perform(row, "restore" if restoring else "disable")
                self.assertEqual(self.file.read_bytes(), later)
                self.assertEqual(self.default.read_bytes(), ENTRY)

    def test_traversal_and_shared_file_hardlinks_are_never_modified(self):
        self.default.write_bytes(ENTRY)
        os.link(self.default, self.file)
        (item,) = self.entries.list()
        self.assertTrue(item["protected"])
        with self.assertRaises(Refused):
            self.entries.perform(dict(item, name="../outside.desktop"), "enable")
        self.assertEqual(self.default.read_bytes(), ENTRY)
