import json
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from actions import (
    PendingAction,
    Refused,
    Target,
    confirmation_time,
    exited,
    read_identity,
    verify_instance,
)
from priority import PendingNice, apply_nice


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


class OperationResultTests(unittest.TestCase):
    """Only the test's own disposable pipe is used. No actual PID receives a signal."""

    def setUp(self):
        self.target = Target("session", 9023, 110, 1000, "fixture")

    def pending(self, kind=PendingAction):
        request = kind.__new__(kind)
        request.target = self.target
        request.created = confirmation_time()
        request.fd, peer = os.pipe()
        self.addCleanup(os.close, peer)
        self.addCleanup(request.close)
        request.check = Mock(return_value="S")
        request.action = "terminate"
        request.old, request.value = 0, 5
        return request

    def test_signal_observation_failure_is_not_an_instruction_to_resend(self):
        for exc in (PermissionError, Refused, IndexError, StopIteration, ValueError):
            with self.subTest(exc=exc):
                request = self.pending()
                fd = request.fd
                with (
                    patch("signal.pidfd_send_signal") as send,
                    patch("actions.exited", return_value=False),
                    patch("actions.read_identity", side_effect=exc),
                ):
                    message = request.confirm()
                send.assert_called_once_with(fd, signal.SIGTERM)
                self.assertIn("已发送", message)
                self.assertIn("核对", message)
                self.assertNotIn("未执行", message)
                self.assertNotIn("重试", message)
                self.assertIsNone(request.fd)
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_invalid_descriptor_is_not_proof_of_exit(self):
        fd, peer = os.pipe()
        os.close(fd)
        self.addCleanup(os.close, peer)
        with self.assertRaises(Refused):
            exited(fd)

    def test_send_denied_before_dispatch_still_reports_permission_failure(self):
        request = self.pending()
        with patch("signal.pidfd_send_signal", side_effect=PermissionError), self.assertRaises(PermissionError):
            request.confirm()
        self.assertIsNone(request.fd)

    def test_changed_owner_after_signal_cannot_confirm_paused_state(self):
        request = self.pending()
        request.action = "pause"
        with (
            patch("signal.pidfd_send_signal"),
            patch("actions.exited", return_value=False),
            patch("actions.read_identity", return_value=(110, 1001, "fixture", "T", 1)),
        ):
            message = request.confirm()
        self.assertNotIn("已确认", message)
        self.assertIn("核对", message)

    def test_nice_readback_failure_after_setting_does_not_claim_refusal(self):
        with (
            patch("os.getpgrp", return_value=self.target.pid),
            patch("priority.verify_request"),
            patch("priority.exited", return_value=False),
            patch("os.setpriority") as change,
            patch("os.getpriority", return_value=5),
            patch("priority.verify_instance", side_effect=IndexError),
        ):
            message = apply_nice(self.target, 0, 5, -1, confirmation_time())
        change.assert_called_once_with(os.PRIO_PROCESS, self.target.pid, 5)
        self.assertIn("已提交", message)
        self.assertIn("核对", message)

    def test_nice_ambiguous_helper_response_keeps_the_result_unconfirmed(self):
        for stdout in (b"", b"\xff", b" ", b"not json", b'[1,"ok"]', b'[true,""]'):
            with self.subTest(stdout=stdout):
                request = self.pending(PendingNice)
                result = subprocess.CompletedProcess([], 0, stdout=stdout)
                with patch("priority.subprocess.run", return_value=result) as run:
                    message = request.confirm()
                run.assert_called_once()
                self.assertIn("核对", message)
                self.assertNotIn("未执行", message)
                self.assertIsNone(request.fd)

    def test_nice_operation_timeout_and_helper_io_errors_do_not_imply_no_change(self):
        for exc in (subprocess.TimeoutExpired("helper", 3), PermissionError(), BrokenPipeError()):
            with self.subTest(exc=exc):
                request = self.pending(PendingNice)
                with patch("priority.subprocess.run", side_effect=exc):
                    message = request.confirm()
                self.assertIn("核对", message)
                self.assertNotIn("未执行", message)
                self.assertIsNone(request.fd)

    def test_only_verified_outcomes_permit_an_automatic_close(self):
        from actions import Confirmed

        for verified in (False, True):
            with self.subTest(verified=verified):
                request = self.pending(PendingNice)
                text = "已确认" if verified else "结果待核对"
                result = subprocess.CompletedProcess([], 0, stdout=json.dumps([verified, text]).encode())
                with patch("priority.subprocess.run", return_value=result):
                    message = request.confirm()
                self.assertEqual(message, text)
                self.assertEqual(isinstance(message, Confirmed), verified)
        request = self.pending()
        with patch("signal.pidfd_send_signal"), patch("actions.exited", return_value=True):
            self.assertIsInstance(request.confirm(), Confirmed)

    def test_nice_success_requires_the_requested_value(self):
        from actions import Confirmed

        for actual in (4, 5):
            with (
                self.subTest(actual=actual),
                patch("os.getpgrp", return_value=self.target.pid),
                patch("priority.verify_request"),
                patch("priority.exited", return_value=False),
                patch("os.setpriority") as change,
                patch("os.getpriority", return_value=actual),
                patch("priority.verify_instance"),
            ):
                result = apply_nice(self.target, 0, 5, -1, confirmation_time())
            change.assert_called_once_with(os.PRIO_PROCESS, self.target.pid, 5)
            self.assertEqual(isinstance(result, Confirmed), actual == 5)
