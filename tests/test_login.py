import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from login import Login, LoginError


class LoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = patch.dict(os.environ, XDG_CONFIG_HOME=temp.name)
        config.start()
        self.addCleanup(config.stop)
        self.login = Login()
        self.private_modes = not (Path(temp.name).stat().st_mode & 0o077)

    def test_opt_in_only_and_reversible_without_autostart_links(self):
        self.assertFalse(self.login.active())
        self.assertFalse(self.login.path.exists())
        if not self.private_modes:
            with self.assertRaises(LoginError):
                self.login.change(True)
            self.assertFalse(self.login.path.exists())
            return
        self.login.change(True)
        self.assertTrue(Login().active())
        self.assertEqual(self.login.path.stat().st_mode & 0o777, 0o600)
        self.assertFalse((Path(os.environ["XDG_CONFIG_HOME"]) / "autostart").exists())
        self.login.change(False)
        self.assertFalse(Login().active())
        self.assertFalse(self.login.path.exists())

    def test_never_overwrite_or_remove_foreign_preferences(self):
        self.login.path.parent.mkdir(mode=0o700)
        self.login.path.write_bytes(b"unrelated")
        for operation in (self.login.active, lambda: self.login.change(True), lambda: self.login.change(False)):
            with self.assertRaises(LoginError):
                operation()
        self.assertEqual(self.login.path.read_bytes(), b"unrelated")

    def test_links_or_insecure_permissions_do_not_grant_background_consent(self):
        path = self.login.path
        path.parent.mkdir(mode=0o700)
        path.write_bytes(b"Sky Insight login memory recording v1\n")
        path.chmod(0o644)
        with self.assertRaises(LoginError):
            self.login.active()
        path.chmod(0o600)
        other = path.with_suffix(".other")
        path.rename(other)
        path.symlink_to(other)
        with self.assertRaises(LoginError):
            self.login.active()
        with self.assertRaises(LoginError):
            self.login.change(False)
        self.assertTrue(other.is_file())
        self.assertTrue(path.is_symlink())

    def test_second_instance_cannot_race_a_changed_setting(self):
        self.assertFalse(self.login.active())
        if self.private_modes:
            Login().change(True)
        else:
            self.login.path.parent.mkdir()
            self.login.path.write_bytes(b"foreign contents")
        with self.assertRaises(LoginError):
            self.login.change(False)
        if self.private_modes:
            self.assertTrue(Login().active())
        else:
            self.assertEqual(self.login.path.read_bytes(), b"foreign contents")

    def test_relative_config_home_is_never_used(self):
        with patch.dict(os.environ, XDG_CONFIG_HOME="relative"):
            self.assertEqual(Login().path.parent, Path.home() / ".config/sky-insight")
