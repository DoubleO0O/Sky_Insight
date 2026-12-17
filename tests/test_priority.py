import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from actions import Refused, Target, fd_pid
from priority import PendingNice, apply_nice, check_scope


class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.target = Target("boot", 2205, 1771, 1000, "fixture")

    def test_no_implied_change_invalid_or_equal_nice(self):
        for nice in (-21, 20, True, "4", 2.5, 0):
            with patch("os.pidfd_open") as open_fd, self.assertRaises(Refused):
                PendingNice(self.target, 0, nice)
            open_fd.assert_not_called()

    def test_foreign_session_and_non_leader_rejected(self):
        for session, group in [(10, 2205), (9, 10)]:
            with (
                patch("os.getsid", side_effect=lambda pid, s=session: s if pid else 9),
                patch("os.getpgid", return_value=group),
                patch("os.setpriority") as change,
                self.assertRaises(Refused),
            ):
                check_scope(self.target, 0)
            change.assert_not_called()

    def test_pidfd_info_must_name_this_task(self):
        self.assertEqual(fd_pid("pos:\t0\nPid:\t252\nNSpid:\t23\n"), 252)
        for info in (
            "Pid:\t-1\n",
            "Pid:\t0\n",
            "NSpid:\t3\n",
            "Pid:\t5\nPid:\t7\n",
            "Pid:\t２\n",
            "Pid:\t2147483648\n",
            "Pid:\t" + "5" * 5000,
        ):
            with self.assertRaises(Refused):
                fd_pid(info)

    def test_without_the_number_pinned_no_syscall_is_issued(self):
        with (
            patch("os.getpgrp", return_value=951),
            patch("os.setpriority") as change,
            self.assertRaises(Refused),
        ):
            apply_nice(self.target, 0, 5, -1, 0)
        change.assert_not_called()

    def test_stale_confirmation_cannot_change_priority(self):
        with (
            patch("os.getpgrp", return_value=self.target.pid),
            patch("time.monotonic", return_value=2),
            patch("time.clock_gettime", return_value=61),
            patch("priority.verify_request") as verify,
            patch("priority.exited", return_value=False),
            patch("priority.verify_instance"),
            patch("os.getpriority", return_value=5),
            patch("os.setpriority") as change,
            self.assertRaises(Refused),
        ):
            apply_nice(self.target, 0, 5, -1, 1)
        verify.assert_not_called()
        change.assert_not_called()

    def test_priority_changed_by_another_process(self):
        with (
            patch("os.getsid", return_value=1),
            patch("os.getpgid", return_value=self.target.pid),
            patch("os.sched_getscheduler", return_value=os.SCHED_OTHER),
            patch("os.getpriority", return_value=4),
            self.assertRaises(Refused),
        ):
            check_scope(self.target, 0)
