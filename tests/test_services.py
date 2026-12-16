"""Exercise the same policy and identity checks used for real D-Bus calls."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from services import Manager, Refused, actions, combine_units, valid_service


def row(**changes):
    values = {
        "name": "example.service",
        "scope": "user",
        "state": "inactive",
        "sub": "dead",
        "file": "disabled",
        "load": "loaded",
        "path": "/org/freedesktop/systemd1/unit/example_2eservice",
        "definition": "/usr/lib/systemd/user/example.service",
        "invocation": [],
        "job": 0,
        "result": "success",
        "can_start": True,
        "can_stop": True,
        "changed": False,
        "status": 0,
        "description": "Sample",
    }
    return {**values, **changes}


class Fake(Manager):
    def __init__(self, item):
        self.scope = "user"
        self.item = item
        self.sent = []

    def detail(self, name):
        return self.item.copy()

    def call(self, method, signature, args, **kwargs):
        self.sent.append((method, signature, args, kwargs))
        if method == "EnableUnitFiles":
            self.item.update(file="enabled")
            return True, [("symlink", "/link", "/target")]
        if method == "DisableUnitFiles":
            self.item.update(file="disabled")
            return ([("unlink", "/link", "")],)
        if method == "StartUnit":
            self.item.update(state="active")
        if method == "StopUnit":
            self.item.update(state="inactive")
        return ("/org/freedesktop/systemd1/job/1",)


class ServiceTests(unittest.TestCase):
    def manager_starting(self, scope="user"):
        manager = Manager.__new__(Manager)
        manager.scope = scope
        manager.bus = Mock()
        manager.glib = SimpleNamespace(Variant=Mock(), Error=RuntimeError)
        manager.gio = SimpleNamespace(
            DBusCallFlags=SimpleNamespace(NONE=0),
            DBusError=SimpleNamespace(get_remote_error=str),
        )
        return manager

    @patch("services.time.sleep")
    def test_new_session_waits_for_the_manager_name_only(self, sleep):
        manager = self.manager_starting()
        pending = RuntimeError("org.freedesktop.DBus.Error.NameHasNoOwner")
        response = Mock()
        response.unpack.return_value = (":1.4",)
        manager.bus.call_sync.side_effect = [pending, pending, response]
        self.assertEqual(manager._manager_owner(), ":1.4")
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(
            [call.args[3] for call in manager.bus.call_sync.call_args_list],
            ["GetNameOwner"] * 3,
        )

    @patch("services.time.sleep")
    def test_missing_manager_is_bounded_and_other_errors_are_immediate(self, sleep):
        for scope, error, attempts in (
            ("user", "NameHasNoOwner", 6),
            ("system", "NameHasNoOwner", 1),
            ("user", "AccessDenied", 1),
            ("user", "Disconnected", 1),
        ):
            manager = self.manager_starting(scope)
            manager.bus.call_sync.side_effect = RuntimeError(
                "org.freedesktop.DBus.Error." + error
            )
            with self.assertRaises(RuntimeError):
                manager._manager_owner()
            self.assertEqual(manager.bus.call_sync.call_count, attempts)
        self.assertLess(sum(call.args[0] for call in sleep.call_args_list), 1)

    def test_running_and_enabled_are_independent_and_unloaded_units_are_visible(self):
        units = [
            ("a.service", "local", "loaded", "active", "running", "", "/a", 0, "", "/")
        ]
        files = [
            ("/etc/systemd/system/a.service", "disabled"),
            ("b.service", "enabled"),
        ]
        items = combine_units("system", units, files)
        self.assertEqual(
            [(s["name"], s["file"], s["state"]) for s in items],
            [("a.service", "disabled", "active"), ("b.service", "enabled", "inactive")],
        )

    def test_validation_rejects_globs_paths_templates_and_other_unit_types(self):
        for name in (
            "foo*.service",
            "-x.service",
            "a@.service",
            "a.socket",
            "../a.service",
            "x.service\ny.service",
            "a?.service",
            "foo[ab].service",
        ):
            self.assertFalse(valid_service(name), name)
        self.assertTrue(valid_service("test@job-22.service"))

    def test_critical_alias_masked_and_busy_units_are_protected(self):
        for name in (
            "systemd-logind.service",
            "dbus-broker.service",
            "NetworkManager.service",
            "sshd.service",
            "user@1000.service",
            "display-manager.service",
            "sky-mirror.service",
            "polkit.service",
            "getty@tty1.service",
        ):
            self.assertFalse(actions(row(name=name, scope="system")), name)
        for changes in (
            {"file": "alias"},
            {"file": "masked"},
            {"job": 5},
            {"changed": True},
            {"state": "activating"},
            {"load": "error"},
        ):
            self.assertFalse(actions(row(**changes)))

    def test_stale_identity_and_permission_change_never_launch_a_job(self):
        for changes in (
            {"scope": "system"},
            {"invocation": [8]},
            {"revision": ["new-bus", ":1.1", "boot"]},
            {"definition": "/new"},
            {"state": "active"},
            {"can_start": False},
            {"job": 1},
            {"file": "enabled"},
        ):
            manager = Fake(row(**changes))
            with self.assertRaises(Refused):
                manager.perform(row(), "start")
            self.assertEqual(manager.sent, [])

    def test_activations_target_exactly_one_name_without_replacing_other_jobs(self):
        for action, state in (
            ("start", "inactive"),
            ("stop", "active"),
            ("restart", "active"),
        ):
            current = row(state=state)
            manager = Fake(current.copy())
            manager.perform(current, action)
            self.assertEqual(
                manager.sent[0][:3],
                (action.capitalize() + "Unit", "(ss)", (current["name"], "fail")),
            )
            self.assertTrue(manager.sent[0][3]["interactive"])

    def test_enable_and_disable_do_not_start_stop_or_force_replace(self):
        manager = Fake(row())
        manager.perform(row(), "enable")
        manager.perform(row(file="enabled"), "disable")
        self.assertEqual(
            [call[2] for call in manager.sent],
            [(["example.service"], False, False), (["example.service"], False)],
        )

    def test_unexpected_action_is_refused_before_dbus(self):
        manager = Fake(row())
        with self.assertRaises(Refused):
            manager.perform(row(), "kill")
        self.assertEqual(manager.sent, [])
