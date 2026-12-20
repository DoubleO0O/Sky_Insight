import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from archive import Full, Policy
from recording import Recorder
from test_archive import point


class Storage:
    def __init__(self):
        self.records = []
        self.closed = False
        self.gate = threading.Event()
        self.gate.set()

    def append(self, item):
        self.gate.wait(3)
        self.records.append(item)

    def stats(self):
        return {"bytes": 4096, "count": len(self.records)}

    def close(self):
        self.closed = True


class RecordingTests(unittest.TestCase):
    def test_writer_start_failure_is_visible_and_leaves_the_archive_unopened(self):
        for error in (RuntimeError, OSError, MemoryError):
            with self.subTest(error=error), patch("recording.open_file") as opening:
                recorder = Recorder("/sample", Policy())
                with patch.object(recorder.thread, "start", side_effect=error):
                    recorder.start()
                self.assertFalse(recorder.active)
                self.assertTrue(recorder.failure)
                self.assertIn("无法启动", recorder.status())
                recorder.offer(point(1))
                self.assertTrue(recorder.queue.empty())
                opening.assert_not_called()

    def test_delay_pause_and_stop_do_not_create_backfilled_samples(self):
        store = Storage()
        recorder = Recorder("/sample", Policy(period=3))
        with patch("recording.open_file", return_value=store):
            recorder.start()
            for i in range(6):
                recorder.offer(point(i))
            recorder.pause(True)
            recorder.offer(point(6))
            recorder.pause(False)
            recorder.offer(point(7))
            recorder.stop()
            recorder.thread.join(2)
        self.assertEqual([p.seq for p in store.records], [0, 3, 7])
        self.assertIn("暂停", store.records[-1].gap)
        self.assertTrue(store.closed)
        self.assertFalse(recorder.active)

    def test_queue_overflow_is_bounded_and_visible(self):
        store = Storage()
        store.gate.clear()
        recorder = Recorder("/sample", Policy(period=1))
        with patch("recording.open_file", return_value=store):
            recorder.start()
            for i in range(100):
                recorder.offer(point(i))
            self.assertLessEqual(recorder.queue.qsize(), 4)
            self.assertGreaterEqual(recorder.dropped, 95)
            store.gate.set()
            recorder.stop()
            recorder.thread.join(2)
        self.assertTrue(store.closed)

    def test_storage_failure_disables_only_the_writer(self):
        recorder = Recorder("/sample", Policy())
        with patch("recording.open_file", side_effect=Full("空间不足")):
            recorder.start()
            recorder.thread.join(2)
        self.assertFalse(recorder.active)
        self.assertTrue(recorder.failure)
        self.assertEqual(recorder.status(), "空间不足")
        recorder.offer(point(9))
        self.assertTrue(recorder.queue.empty())
