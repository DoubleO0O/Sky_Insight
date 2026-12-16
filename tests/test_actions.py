from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from actions import PendingAction, Target, Refused, read_identity


class ActionTests(unittest.TestCase):
    def test_cannot_operate_on_pid_one(self):
        with self.assertRaises(Refused):
            PendingAction(Target("b", 1, 1, 1, "system"), "kill")

    def test_self_is_protected(self):
        with self.assertRaises(Refused):
            PendingAction(Target("a", os.getpid(), 0, os.getuid(), "self"), "pause")

    def test_other_user_is_refused_before_pidfd_open(self):
        with patch("actions.os.pidfd_open") as acquire:
            with self.assertRaises(Refused):
                PendingAction(Target("a", 1000123, 5, os.getuid() + 1, "other"), "pause")
            acquire.assert_not_called()

    def test_old_exit_marker_cannot_be_turned_into_live_target(self):
        with self.assertRaises(Refused):
            Target.from_row({"boot": "b"}, {"exited": True})

    def test_unrecognized_action_is_rejected(self):
        with self.assertRaises(Refused):
            PendingAction(Target("b", 90000, 0, os.getuid(), "probe"), "arbitrary")

    def test_read_identity_self(self):
        start, uid, name, _, parent = read_identity(os.getpid())
        self.assertTrue(start > 0 and uid == os.getuid() and name)
        self.assertEqual(parent, os.getppid())
