import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from actions import (
    PendingAction,
    Refused,
    Target,
    confirmation_time,
    read_identity,
    verify_instance,
)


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

    def test_resume_cannot_revive_a_confirmation_that_expired_while_asleep(self):
        target = Target("session", 9023, 110, 1000, "fixture")
        with (
            patch("actions.exited", return_value=False),
            patch("time.monotonic", return_value=7),
            patch("time.clock_gettime", return_value=90),
            patch("actions.read_identity", return_value=(110, 1000, "fixture", "S", 1)),
            patch("pathlib.Path.read_text", return_value="session"),
            patch("os.geteuid", return_value=1000),
            patch("signal.pidfd_send_signal") as signal,
            self.assertRaisesRegex(Refused, "已过期"),
        ):
            verify_instance(target, 42, 5)
        signal.assert_not_called()

    def test_read_identity_self(self):
        start, uid, name, _, parent = read_identity(os.getpid())
        self.assertTrue(start > 0 and uid == os.getuid() and name)
        self.assertEqual(parent, os.getppid())

    def test_mismatched_proc_mount_refuses_before_acquiring_a_handle(self):
        target = Target("session", 123456, 110, 1000, "fixture")
        with (
            patch("os.geteuid", return_value=1000),
            patch("os.readlink", return_value=str(os.getpid() + 5)),
            patch("os.pidfd_open") as acquire,
            patch("signal.pidfd_send_signal") as send,
            self.assertRaisesRegex(Refused, "编号空间"),
        ):
            PendingAction(target, "pause")
        acquire.assert_not_called()
        send.assert_not_called()

    def test_live_handle_for_another_task_never_receives_a_signal(self):
        # A correct-looking row is insufficient when the kernel handle and
        # the procfs-mounted PID namespace disagree. No signal leaves the test.
        target = Target(
            Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            os.getpid() + 1,
            110,
            1000,
            "fixture",
        )
        fd = os.pidfd_open(os.getpid())
        self.addCleanup(os.close, fd)
        with (
            patch("os.geteuid", return_value=1000),
            patch("actions.read_identity", return_value=(110, 1000, "fixture", "S", 1)),
            patch("signal.pidfd_send_signal") as send,
            self.assertRaisesRegex(Refused, "句柄"),
        ):
            verify_instance(target, fd, confirmation_time())
        send.assert_not_called()
