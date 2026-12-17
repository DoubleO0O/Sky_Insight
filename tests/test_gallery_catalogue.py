"""An optional Gallery catalogue is untrusted data, never an install plan."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import gallery_catalogue as catalogue
from partners import Refused

VERSION = "0.1.0-25"


def entry(key, state="待验证", version=VERSION, selected=True):
    return {
        "package": "sky-gallery-" + key,
        "title": "测试组件",
        "version": version,
        "selected": selected,
        "verified": False,
        "state": state,
        "formats": ["jpeg"],
        "dependencies": ["ignored"],
    }


def envelope(**modules):
    return {
        "schema": 1,
        "core": {"package": "sky-gallery", "version": VERSION},
        "modules": modules or {"raster": entry("raster")},
        "owns_first_login": False,
        "read_only": True,
    }


def decode(payload):
    return catalogue.parse(json.dumps(payload).encode(), 0)


class CatalogueTests(unittest.TestCase):
    def test_selection_is_independent_from_installation_and_verification(self):
        data = decode(
            envelope(
                raster=entry("raster"),
                editor=entry("editor", "已安装停用", selected=False),
                raw=entry("raw", "未安装", None),
                broken=entry("broken", "故障", "0.1.0-23"),
            )
        )
        self.assertEqual(data["core"], VERSION)
        self.assertFalse(data["navigate"])
        self.assertEqual(len(data["items"]), 4)
        rows = {row["package"]: row for row in data["items"]}
        self.assertEqual(rows["sky-gallery-raster"]["status"], "待验证")
        self.assertFalse(rows["sky-gallery-editor"]["selected"])
        self.assertIsNone(rows["sky-gallery-raw"]["version"])
        self.assertTrue(rows["sky-gallery-raw"]["selected"])
        self.assertEqual(rows["sky-gallery-broken"]["version"], "0.1.0-23")
        self.assertNotIn("ignored", str(data))

    def test_ignore_unrelated_data_and_never_echo_untrusted_error_text(self):
        data = decode(envelope(raster=dict(entry("raster"), private="/secret", argv=["--install"])))
        self.assertNotIn("secret", str(data))
        self.assertNotIn("--install", str(data))
        for code, expected in (("M-LOCK", "软件包"), ("M-CHANGED", "变化"), ("/secret", "读取")):
            with self.subTest(code=code), self.assertRaises(Refused) as err:
                catalogue.parse(json.dumps({"schema": 1, "error": code}).encode(), 1)
            self.assertNotIn("secret", str(err.exception))
            self.assertIn(expected, str(err.exception))

    def test_invalid_contract_is_rejected_in_full(self):
        for key, value in (
            ("read_only", 1),
            ("owns_first_login", True),
            ("schema", True),
            ("schema", 2),
            ("core", {"package": "other", "version": VERSION}),
            ("core", {"package": "sky-gallery", "version": "1\nwrong"}),
            ("modules", None),
            ("modules", {"../../other": entry("../../other")}),
            ("modules", {str(n): entry(str(n)) for n in range(513)}),
        ):
            with self.subTest(field=key), self.assertRaises(Refused):
                decode({**envelope(), key: value})
        for key, value in (
            ("package", "sky-gallery-other"),
            ("selected", 1),
            ("selected", False),
            ("verified", True),
            ("title", "\u202ehidden"),
            ("title", "file\npath"),
            ("title", "/private/file"),
            ("state", "启用"),
            ("state", "未安装"),
            ("state", "未知命令"),
            ("version", None),
            ("version", "0.1.0-1"),
        ):
            with self.subTest(field=key, value=value), self.assertRaises(Refused):
                decode(envelope(raster=entry("raster"), bad={**entry("bad"), key: value}))

    def test_duplicate_keys_malformed_or_oversized_data_and_failure_exit(self):
        valid = json.dumps(envelope()).encode()
        for payload, code in (
            (valid, 1),
            (b'{"schema":1,' + valid[1:], 0),
            (valid + b" " * 262144, 0),
            (b"\xff", 0),
            (b"[" * 2000, 0),
            (b"null", 0),
        ):
            with self.subTest(length=len(payload), code=code), self.assertRaises(Refused):
                catalogue.parse(payload, code)

    def test_use_only_fixed_read_only_command_without_desktop_or_loader_environment(self):
        before = {
            "HOME": "/tmp/isolated",
            "XDG_CONFIG_HOME": "/tmp/isolated/config",
            "DISPLAY": ":99",
            "WAYLAND_DISPLAY": "unused",
            "DBUS_SESSION_BUS_ADDRESS": "unused",
            "PYTHONPATH": "/tmp/untrusted",
            "LD_PRELOAD": "untrusted",
        }
        with (
            patch.dict(os.environ, before, clear=True),
            patch.object(catalogue, "installation", return_value=(1,)),
            patch.object(
                catalogue, "run", return_value=(json.dumps(envelope()).encode(), 0)
            ) as run,
        ):
            reply = catalogue.snapshot(Event())
        self.assertIn("items", reply)
        args, env, _ = run.call_args.args
        self.assertEqual(args, ["/usr/bin/sky-gallery", "--catalogue-v1"])
        self.assertEqual(env["XDG_CONFIG_HOME"], before["XDG_CONFIG_HOME"])
        self.assertEqual(env["HOME"], before["HOME"])
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertFalse((set(before) - {"HOME", "XDG_CONFIG_HOME"}) & set(env))

    def test_changed_package_and_missing_provider_leave_no_stale_items(self):
        with (
            patch.object(catalogue, "installation", side_effect=[(1,), (2,)]),
            patch.object(catalogue, "run", return_value=(json.dumps(envelope()).encode(), 0)),
        ):
            self.assertIn("变化", catalogue.snapshot(Event())["error"])
        with patch.object(catalogue, "installation", side_effect=FileNotFoundError):
            self.assertIn("未安装", catalogue.snapshot(Event())["error"])

    def test_limits_stop_only_the_private_reader_and_do_not_wait_for_full_output(self):
        token = Event()
        for program, error in (
            ("import time;time.sleep(5)", TimeoutError),
            ("import os;os.write(1,b'X'*300000)", Refused),
        ):
            with self.subTest(program=program), self.assertRaises(error):
                catalogue.run([sys.executable, "-IBc", program], {}, token, timeout=0.6)
        token.set()
        with patch.object(subprocess, "Popen") as start, self.assertRaises(TimeoutError):
            catalogue.run(["unused"], {}, token)
        start.assert_not_called()
