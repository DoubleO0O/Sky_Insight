"""Exercise concurrent editors at the actual Linux rename boundary."""

import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import config_files
from config_files import Conflict, change, identity


class ConcurrentChanges(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "setting"
        self.path.write_bytes(b"approved original")
        self.previous = identity(self.path.stat()), self.path.read_bytes()

    def race(self, data, save):
        rename = config_files.rename
        calls = []

        def swap(*args):
            calls.append(args[-1])
            if len(calls) == 1:
                save()
            return rename(*args)

        with patch("config_files.rename", swap), self.assertRaises(Conflict):
            change(self.path, self.previous, data)
        self.assertEqual(len(calls), 2, "the unexpected file must be returned")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def replace(self):
        incoming = self.root / "editor"
        incoming.write_bytes(b"another program")
        incoming.replace(self.path)

    def test_exchange_returns_the_unexpected_file_to_its_owner(self):
        self.race(b"updated", self.replace)
        self.assertEqual(self.path.read_bytes(), b"another program")

    def test_remove_returns_the_unexpected_file_to_its_owner(self):
        self.race(None, self.replace)
        self.assertEqual(self.path.read_bytes(), b"another program")

    def test_in_place_change_with_matching_size_and_mtime_is_detected(self):
        original = self.path.stat()

        def edit():
            self.path.write_bytes(b"x" * original.st_size)
            os.utime(self.path, ns=(original.st_atime_ns, original.st_mtime_ns))

        self.race(b"updated", edit)
        self.assertEqual(self.path.read_bytes(), b"x" * original.st_size)

    def test_unrelated_link_is_not_followed_even_during_rollback(self):
        with tempfile.TemporaryDirectory(dir=self.root.parent) as directory:
            other = Path(directory) / "file"
            other.write_bytes(b"unrelated")

            def replace():
                self.path.unlink()
                self.path.symlink_to(other)

            self.race(None, replace)
            self.assertTrue(self.path.is_symlink())
            self.assertEqual(self.path.readlink(), other)
            self.assertEqual(other.read_bytes(), b"unrelated")

    def test_changed_fallback_restores_the_personal_override(self):
        def refuse():
            self.assertFalse(self.path.exists())
            raise Conflict("fallback changed")

        with self.assertRaisesRegex(Conflict, "fallback changed"):
            change(self.path, self.previous, None, after=refuse)
        self.assertEqual(self.path.read_bytes(), self.previous[1])
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_a_second_writer_is_never_overwritten_to_restore_an_old_version(self):
        for data in (b"updated", None):
            with self.subTest(remove=data is None):
                before = identity(self.path.stat()), self.path.read_bytes()
                self.assertFalse(list(self.root.glob(".sky-insight-recovery-*")))

                def save_again():
                    self.replace()
                    raise Conflict("concurrent writer")

                with self.assertRaisesRegex(Conflict, "original") as problem:
                    change(self.path, before, data, after=save_again)
                self.assertEqual(self.path.read_bytes(), b"another program")
                (folder,) = self.root.glob(".sky-insight-recovery-*")
                self.assertIn(folder.name, str(problem.exception))
                self.assertEqual(folder.stat().st_mode & 0o077, 0)
                self.assertEqual((folder / "original").read_bytes(), before[1])
                (folder / "original").unlink()
                folder.rmdir()

    def test_unsupported_exchange_fails_closed_without_deleting_the_original(self):
        with (
            patch(
                "config_files.rename",
                side_effect=OSError(errno.EOPNOTSUPP, "unsupported"),
            ),
            self.assertRaises(OSError),
        ):
            change(self.path, self.previous, b"new data")
        self.assertEqual(self.path.read_bytes(), self.previous[1])
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_staged_content_is_checked_before_replacement(self):
        with (
            patch.object(os, "fsync", lambda fd: os.pwrite(fd, b"!", 0)),
            self.assertRaises(Conflict),
        ):
            change(self.path, self.previous, b"new data")
        self.assertEqual(self.path.read_bytes(), self.previous[1])
        self.assertEqual(list(self.root.iterdir()), [self.path])
