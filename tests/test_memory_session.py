import fcntl
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from history import Timeline
from memory_session import MemorySession, SessionError
from test_history import sample


class SessionTests(unittest.TestCase):
    def test_nonprinting_process_label_does_not_break_history_or_change_its_target(self):
        line = Timeline()
        frame = sample(1)
        row = frame["processes"][0]
        row.update(name="文\u00a0档\u200b", scope="/app.slice/app-含\u202e控制.service", uid=1000)
        pin = ("demo", row["pid"], row["start"])
        recorded = line.append(frame, {pin})
        fd = MemorySession(line, {pin}, "balanced").seal()
        self.addCleanup(os.close, fd)
        restored = MemorySession.read(fd)
        self.assertEqual(list(restored.line.points), [recorded])
        consumer = recorded.tasks[0]
        self.assertEqual(consumer.key(frame["boot"]), pin)
        self.assertEqual(consumer.name, "文 档�")
        self.assertEqual(consumer.app_name, "含�控制")
        self.assertEqual(row["name"], "文\u00a0档\u200b")

    def test_unreadable_point_refuses_handoff_before_the_live_session_is_replaced(self):
        line = Timeline()
        point = line.append(sample(1))
        line.remember(replace(point, wall_ms=-1))
        with self.assertRaises(SessionError):
            fd = MemorySession(line, set(), "balanced").seal()
            os.close(fd)
        self.assertEqual(line.points[0], point)
        self.assertEqual(len(line.points), 2)

    def test_sealed_transfer_keeps_limits_instances_and_gaps(self):
        line = Timeline(minutes=30)
        line.expected_ms = 500
        pins = {("demo", 8, 1)}
        for i in [1, 2, 4]:
            line.append(sample(i), pins)
        fd = MemorySession(line, pins, "off").seal()
        self.addCleanup(os.close, fd)
        self.assertFalse(os.get_inheritable(fd))
        self.assertTrue(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & fcntl.F_SEAL_WRITE)
        with self.assertRaises(OSError):
            os.write(fd, b"overwritten")
        session = MemorySession.read(fd)
        self.assertEqual(session.line.points, line.points)
        self.assertEqual(session.line.estimated_bytes, line.estimated_bytes)
        self.assertEqual((session.line.minutes, session.line.expected_ms), (30, 500))
        self.assertEqual(session.line.gaps, 1)
        self.assertEqual(session.pins, pins)
        self.assertEqual(session.mode, "off")
        first = session.line.append(sample(1, offset=5000), session.pins)
        self.assertIn("切换", first.gap)
        self.assertTrue(first.tasks[0].pinned)
        self.assertIsNone(session.line.append(sample(2, offset=5000), pins).gap)

    def test_real_file_and_unsealed_descriptor_rejected(self):
        with tempfile.TemporaryFile() as normal, self.assertRaises(SessionError):
            MemorySession.read(normal.fileno())
        fd = os.memfd_create("test", os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, fd)
        with self.assertRaises(SessionError):
            MemorySession.read(fd)

    def test_transfer_never_restores_wake_heavy_gpu_mode_or_arbitrary_interval(self):
        line = Timeline()
        self.assertEqual(MemorySession(line, set(), "full").mode, "balanced")
        line.expected_ms = 1
        with self.assertRaises(SessionError):
            MemorySession(line, set(), "balanced").seal()

    def test_only_pins_from_the_present_history_survive(self):
        line = Timeline()
        line.append(sample(1))
        fd = MemorySession(line, {("old", 9, 77)}, "eco").seal()
        self.addCleanup(os.close, fd)
        self.assertEqual(MemorySession.read(fd).pins, set())
