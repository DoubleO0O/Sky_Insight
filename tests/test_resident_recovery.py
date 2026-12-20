"""Exercise the memory recorder without a desktop, bus or sampler process."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import Timeline
from memory_session import MemorySession, SessionError
from resident import Resident
from test_feed import read_raw
from test_history import sample


class ResidentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.line = Timeline()
        self.session = MemorySession(self.line, {("demo", 8, 1)}, "eco")
        self.app = Resident(self.session)
        self.app.quit = Mock()
        self.app.hold = Mock()
        self.app.get_dbus_connection = Mock(return_value=Mock())
        self.app.send_notification = Mock()
        self.app.withdraw_notification = Mock()
        self.feed = Mock(started_ms=1000, dropped=0)
        self.start = self.enterContext(patch("resident.Feed", return_value=self.feed))
        self.enterContext(patch("resident.Gio.bus_watch_name_on_connection", return_value=1))
        self.enterContext(patch("resident.Gio.bus_unwatch_name"))
        self.enterContext(patch("resident.GLib.timeout_add", return_value=2))
        self.remove = self.enterContext(patch("resident.GLib.source_remove"))
        self.enterContext(patch("resident.fresh", return_value=True))
        self.enterContext(patch("resident.GLib.idle_add", lambda cb, *args: cb(*args)))
        self.thread = self.enterContext(patch("resident.Thread"))
        self.thread.return_value.start.side_effect = self.app.export

    def start_recording(self):
        self.app.do_activate()
        self.app.sample(sample(1))
        self.assertTrue(self.app.sampling.action.get_state().unpack())

    def check_reopen(self):
        self.app.do_activate()
        self.start.assert_called_once()
        self.app.quit.assert_called_once()
        self.assertIsNotNone(self.app.transfer)
        self.addCleanup(os.close, self.app.transfer)
        restored = MemorySession.read(self.app.transfer)
        self.assertEqual(restored.line.points, self.line.points)
        self.assertEqual(restored.pins, self.session.pins)
        self.assertEqual(restored.mode, "eco")
        self.assertIn("切换", restored.line.append(sample(2)).gap)

    def test_eof_releases_sampler_and_preserves_history_for_reopen(self):
        self.start_recording()
        self.app.sample(read_raw(b"")[0])
        self.app.quit.assert_not_called()
        self.feed.close.assert_called_once()
        self.remove.assert_called_once_with(2)
        self.assertFalse(self.app.sampling.action.get_state().unpack())
        self.assertEqual(self.app.status.get_state().unpack(), ("delayed", 1))
        self.app.sample(sample(2))
        self.assertEqual(len(self.line.points), 1)
        self.check_reopen()
        self.feed.close.assert_called_once()

    def test_bad_frame_allows_explicit_stop_without_reopen(self):
        self.start_recording()
        self.app.notify_user()
        self.app.sample(read_raw(b"not json\n")[0])
        self.app.quit.assert_not_called()
        self.assertEqual(self.app.send_notification.call_count, 2)
        self.app.status.activate(None)
        self.app.quit.assert_called_once()
        self.app.withdraw_notification.assert_called_once()
        self.assertIsNone(self.app.transfer)
        self.feed.close.assert_called_once()

    def test_failure_before_first_background_sample_keeps_foreground_history(self):
        self.line.append(sample(1))
        self.start.side_effect = OSError()
        self.app.do_activate()
        self.app.quit.assert_not_called()
        self.assertEqual(self.app.status.get_state().unpack(), ("delayed", 1))
        self.check_reopen()

    def test_no_empty_recorder_left_after_failed_login_start(self):
        self.start.side_effect = OSError()
        self.app.do_activate()
        self.app.quit.assert_called_once()
        self.assertIsNone(self.app.transfer)

    def test_eof_during_reopen_does_not_cancel_the_transfer(self):
        self.start_recording()
        self.thread.return_value.start.side_effect = None
        self.app.do_activate()
        self.app.sample(read_raw(b"")[0])
        self.app.quit.assert_not_called()
        self.app.export()
        self.app.quit.assert_called_once()
        self.assertIsNotNone(self.app.transfer)
        self.addCleanup(os.close, self.app.transfer)
        self.assertEqual(MemorySession.read(self.app.transfer).line.points, self.line.points)

    def test_thread_or_seal_failure_allows_resuming_and_retrying(self):
        self.start_recording()
        self.thread.return_value.start.side_effect = RuntimeError()
        self.app.do_activate()
        self.assertFalse(self.app.opening)
        self.thread.return_value.start.side_effect = self.app.export
        for error in (MemoryError, TypeError, SessionError, OSError):
            with self.subTest(error=error), patch.object(self.session, "seal", side_effect=error):
                self.app.do_activate()
                self.assertFalse(self.app.opening)
                self.app.quit.assert_not_called()
        self.app.sample(sample(2))
        self.assertEqual(len(self.line.points), 2)
        self.check_reopen()

    def test_failed_transfer_after_disconnect_can_retry_without_restarting(self):
        self.start_recording()
        self.app.sample(read_raw(b"")[0])
        with patch.object(self.session, "seal", side_effect=MemoryError):
            self.app.do_activate()
        self.assertFalse(self.app.opening)
        self.app.quit.assert_not_called()
        self.assertEqual(self.app.status.get_state().unpack(), ("delayed", 1))
        self.check_reopen()

    def test_explicit_stop_wins_over_late_transfer(self):
        self.start_recording()
        self.thread.return_value.start.side_effect = None
        self.app.do_activate()
        self.app.status.activate(None)
        fd = self.session.seal()
        self.app.ready(fd)
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertIsNone(self.app.transfer)
        self.app.quit.assert_called_once()

    def test_late_live_sampler_can_resume_with_a_gap(self):
        self.start_recording()
        with patch("resident.fresh", return_value=False):
            self.app.watch_feed()
        self.assertEqual(self.app.status.get_state().unpack(), ("delayed", 1))
        self.feed.close.assert_not_called()
        self.app.sample(sample(2))
        self.assertEqual(self.app.status.get_state().unpack(), ("background", 2))
        self.assertIn("中断", self.line.points[-1].gap)
