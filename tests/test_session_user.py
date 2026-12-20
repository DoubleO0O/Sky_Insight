"""The desktop and recorder must refuse privileged sessions before loading GTK."""

import subprocess
import sys
import unittest
from pathlib import Path

UI = Path(__file__).resolve().parents[1] / "ui"

# Run without site packages or a desktop. The stub credentials affect only
# Python's view of the IDs, never the account under which this test runs.
PROBE = """
import os, runpy, sys
from pathlib import Path

ids = tuple(map(int, sys.argv[1].split(",")))
os.getresuid = lambda: ids
script = Path(sys.argv[2])
sys.path.insert(0, str(script.parent))
sys.argv = sys.argv[2:]
runpy.run_path(str(script), run_name="__main__")
"""


class SessionUserTests(unittest.TestCase):
    def probe(self, ids, entry="main.py", *args):
        return subprocess.run(
            [sys.executable, "-ISB", "-c", PROBE, ids, str(UI / entry), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_root_cannot_activate_a_window_or_background_session(self):
        for script, args in (
            ("main.py", ()),
            ("main.py", ("--emergency",)),
            ("main.py", ("--login",)),
            ("main.py", ("--background-status",)),
            ("main.py", ("--stop-background",)),
            ("main.py", ("--sampling-status",)),
            ("resident.py", ()),
        ):
            with self.subTest(entry=script, args=args):
                result = self.probe("0,0,0", script, *args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("普通用户", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_mixed_real_effective_or_saved_credentials_fail_closed(self):
        for ids in ("0,1000,1000", "1000,0,1000", "1000,1000,0", "1000,1001,1001"):
            with self.subTest(ids=ids):
                result = self.probe(ids)
                self.assertEqual(result.returncode, 1)
                self.assertIn("普通用户", result.stderr)

    def test_version_inspection_never_starts_a_session(self):
        for ids in ("0,0,0", "1000,1000,1000"):
            with self.subTest(ids=ids):
                result = self.probe(ids, "main.py", "--version")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertRegex(result.stdout, r"^Sky Insight [0-9]+\.")
