"""Exercise the same policy and identity checks used for real D-Bus calls."""

import json
import os
import sys
import tempfile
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


class UnitFiles(Manager):
    """Use real unit files, including the unmodified main service definition."""

    def __init__(self, root, *, running=False, name="example-worker.service"):
        self.scope = "user"
        self.owner = ":1.5"
        self.bus = SimpleNamespace(get_guid=lambda: "test-bus")
        self.root = root
        self.name = name
        self.main = root / name
        self.main.write_text("[Service]\nExecStart=/usr/bin/true\n")
        self.running = running
        self.names = [self.name]
        self.roots = [str(root)]
        self.mode = "disabled"
        self.paths = []
        self.sent = []

    def list(self, pattern):
        self.assert_name(pattern)
        return [
            row(
                name=self.name,
                scope=self.scope,
                file=self.mode,
                definition=str(self.main),
                path="/example" if self.running else "",
                load="loaded" if self.running else "unloaded",
                state="active" if self.running else "inactive",
            )
        ]

    def assert_name(self, name):
        if name != self.name:
            raise AssertionError(name)

    def call(self, method, signature, args, **kwargs):
        if method == "Get":
            properties = {
                "UnitPath": self.roots,
                "Id": self.name,
                "Names": self.names,
                "InvocationID": [7],
                "FragmentPath": str(self.main),
                "SourcePath": "",
                "DropInPaths": [str(path) for path in self.paths],
                "CanStart": True,
                "CanStop": True,
                "RefuseManualStart": False,
                "RefuseManualStop": False,
                "NeedDaemonReload": False,
                "Result": "success",
                "ExecMainStatus": 0,
            }
            return (properties[args[1]],)
        self.sent.append(method)
        return ("/job/1",)

    def preview(self):
        # The GUI and the action helper exchange JSON, including revisions.
        return json.loads(json.dumps(self.detail(self.name)))


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def change(self, folder, value="33"):
        directory = self.root / folder
        directory.mkdir(exist_ok=True)
        path = directory / "limits.conf"
        path.write_text(f"[Service]\nRuntimeMaxSec={value}\n")
        return path

    def test_unloaded_service_checks_new_drop_ins_before_start(self):
        for folder in ("example-worker.service.d", "example-.service.d", "service.d"):
            with self.subTest(folder=folder):
                manager = UnitFiles(self.root)
                before = manager.preview()
                self.assertIn("start", actions(before))
                self.change(folder)
                with self.assertRaises(Refused):
                    manager.perform(before, "start")
                self.assertEqual(manager.sent, [])

    def test_loaded_primary_with_critical_manager_alias_is_read_only(self):
        manager = UnitFiles(self.root, running=True, name="ly.service")
        manager.scope = "system"
        manager.mode = "enabled"
        manager.names.extend(["ordinary.service", "display-manager.service"])
        preview = manager.preview()
        self.assertFalse(actions(preview))
        for action in ("stop", "restart", "disable"):
            with self.assertRaises(Refused):
                manager.perform(preview, action)
        self.assertEqual(manager.sent, [])

    def test_unloaded_primary_with_critical_alias_chain_is_read_only(self):
        manager = UnitFiles(self.root, name="ly.service")
        manager.scope = "system"
        config = self.root / "etc"
        config.mkdir()
        manager.roots.insert(0, str(config))
        (self.root / "greeter.service").symlink_to(manager.main.name)
        (config / "display-manager.service").symlink_to(self.root / "greeter.service")
        preview = manager.preview()
        self.assertFalse(actions(preview))
        for action in ("start", "enable"):
            with self.assertRaises(Refused):
                manager.perform(preview, action)
        self.assertEqual(manager.sent, [])

    def test_new_critical_alias_expires_confirmation_before_manager_reload(self):
        for running, action in ((False, "start"), (True, "restart")):
            with self.subTest(running=running):
                manager = UnitFiles(self.root, running=running)
                preview = manager.preview()
                self.assertIn(action, actions(preview))
                alias = self.root / "NetworkManager.service"
                alias.symlink_to(manager.main.name)
                try:
                    with self.assertRaises(Refused):
                        manager.perform(preview, action)
                    self.assertFalse(actions(manager.preview()))
                    self.assertEqual(manager.sent, [])
                finally:
                    alias.unlink()

    def test_ordinary_alias_and_unrelated_critical_unit_remain_manageable(self):
        manager = UnitFiles(self.root, running=True)
        manager.names.append("worker.service")
        (self.root / "worker.service").symlink_to(manager.main.name)
        other = self.root / "other.service"
        other.write_text("[Service]\nExecStart=/usr/bin/false\n")
        (self.root / "display-manager.service").symlink_to(other.name)
        preview = manager.preview()
        self.assertIn("restart", actions(preview))
        manager.perform(preview, "restart")
        self.assertEqual(manager.sent, ["RestartUnit"])

    def test_mask_shadows_lower_priority_alias_until_removed(self):
        manager = UnitFiles(self.root)
        config = self.root / "etc"
        config.mkdir()
        manager.roots.insert(0, str(config))
        mask = config / "display-manager.service"
        mask.symlink_to("/dev/null")
        (self.root / mask.name).symlink_to(manager.main.name)
        preview = manager.preview()
        self.assertIn("enable", actions(preview))
        mask.unlink()
        with self.assertRaises(Refused):
            manager.perform(preview, "enable")
        self.assertFalse(actions(manager.preview()))
        self.assertEqual(manager.sent, [])

    def test_template_alias_protects_the_corresponding_instance(self):
        manager = UnitFiles(self.root, name="worker@tty1.service")
        (self.root / "worker@.service").write_text("[Service]\n")
        (self.root / "getty@tty2.service").symlink_to("worker@.service")
        self.assertIn("start", actions(manager.preview()))
        (self.root / "getty@.service").symlink_to("worker@.service")
        self.assertFalse(actions(manager.preview()))

    def test_ordinary_alias_drop_in_is_checked_for_unloaded_service(self):
        manager = UnitFiles(self.root)
        (self.root / "worker.service").symlink_to(manager.main.name)
        preview = manager.preview()
        self.assertIn("start", actions(preview))
        self.change("worker.service.d")
        with self.assertRaises(Refused):
            manager.perform(preview, "start")
        self.assertEqual(manager.sent, [])

    def test_also_cannot_change_an_unconfirmed_unit_but_keeps_runtime_actions(self):
        for running, mode, change, live in (
            (False, "disabled", "enable", "start"),
            (True, "enabled", "disable", "restart"),
        ):
            with self.subTest(mode=mode):
                manager = UnitFiles(self.root, running=running)
                manager.mode = mode
                manager.main.write_text(
                    "[Install]\nWantedBy=default.target\n"
                    "Also = unnoticed.service\nAlso=\n"
                )
                item = manager.preview()
                self.assertNotIn(change, actions(item))
                self.assertNotIn("unnoticed", json.dumps(item))
                with self.assertRaises(Refused):
                    manager.perform(item, change)
                manager.perform(item, live)
                self.assertEqual(manager.sent, [live.capitalize() + "Unit"])

    def test_install_cannot_create_protected_or_unresolved_aliases(self):
        manager = UnitFiles(self.root)
        for directive in (
            'Alias=ordinary.service "display-manager.service"',
            "Alias = ordinary.service \\\n # skip comment\n ; another\n NetworkManager.service",
            "Alias=ordinary.service \\\n\rNetworkManager.service",
            "Alias=sshd.service\n[Install]\nAlias=other.service",
            "Alias=%i.service",
            "Alias=other.wants/systemd-alert.service",
        ):
            with self.subTest(directive=directive):
                manager.main.write_text("\ufeff[Install]\n" + directive + "\n")
                item = manager.preview()
                self.assertEqual(actions(item), ("start",))
                with self.assertRaises(Refused):
                    manager.perform(item, "enable")
                self.assertEqual(manager.sent, [])

    def test_plain_install_rules_and_explicit_alias_reset_are_supported(self):
        manager = UnitFiles(self.root)
        manager.main.write_text(
            "[Service]\nAlso=unrelated.service\n"
            "[Install]\n# Also=ignored.service\n; Alias=sshd.service\n"
            "WantedBy=default.target\nAlso=\nAlias=display-manager.service\n"
            'Alias=  \nAlias="extra.service" secondary.service\n'
        )
        item = manager.preview()
        self.assertIn("enable", actions(item))
        manager.perform(item, "enable")
        self.assertEqual(manager.sent, ["EnableUnitFiles"])

    def test_install_drop_ins_follow_filename_order_and_search_path_priority(self):
        manager = UnitFiles(self.root, running=True)
        manager.mode = "enabled"
        config = self.root / "etc"
        manager.roots.insert(0, str(config))
        common = self.root / (manager.name + ".d")
        local = config / common.name
        common.mkdir()
        local.mkdir(parents=True)
        (common / "10-vendor.conf").write_text("[Install]\nAlias=gdm.service\n")
        (local / "20-clear.conf").write_text("[Install]\nAlias=\n")
        (common / "30-aux.conf").write_text("[Install]\nAlso=other.service\n")
        mask = local / "30-aux.conf"
        mask.symlink_to("/dev/null")
        before = manager.preview()
        self.assertIn("disable", actions(before))
        mask.unlink()
        with self.assertRaises(Refused):
            manager.perform(before, "disable")
        now = manager.preview()
        self.assertIn("stop", actions(now))
        self.assertNotIn("disable", actions(now))
        self.assertEqual(manager.sent, [])

    def test_template_install_rule_is_checked_before_an_unloaded_instance(self):
        manager = UnitFiles(self.root, name="worker@demo.service")
        drop = self.change("worker@.service.d")
        drop.write_text("[Install]\nAlso=\\\n  systemd-demo.service\n")
        item = manager.preview()
        self.assertEqual(actions(item), ("start",))
        with self.assertRaises(Refused):
            manager.perform(dict(item, install_blocked=False), "enable")
        self.assertEqual(manager.sent, [])

    def test_install_alias_conflict_rechecks_names_outside_the_loaded_unit(self):
        manager = UnitFiles(self.root)
        manager.main.write_text("[Install]\nAlias=other.service\n")
        before = manager.preview()
        self.assertIn("enable", actions(before))
        other = self.root / "other.service"
        other.write_text("[Service]\nExecStart=/usr/bin/false\n")
        with self.assertRaises(Refused):
            manager.perform(before, "enable")
        self.assertEqual(actions(manager.preview()), ("start",))
        other.unlink()
        dangling = self.root / "display-manager.service"
        dangling.symlink_to(other.name)
        self.assertEqual(actions(manager.preview()), ("start",))
        dangling.unlink()
        other.symlink_to(manager.main.name)
        self.assertIn("enable", actions(manager.preview()))
        self.assertEqual(manager.sent, [])

    def test_install_alias_cannot_shadow_an_existing_template_instance(self):
        manager = UnitFiles(self.root, name="worker@demo.service")
        manager.main.write_text("[Install]\nAlias=other@.service\n")
        self.assertIn("enable", actions(manager.preview()))
        manager.main.write_text("[Install]\nAlias=getty@.service\n")
        self.assertEqual(actions(manager.preview()), ("start",))
        manager.main.write_text("[Install]\nAlias=other@demo.service\n")
        (self.root / "other@.service").write_text("[Service]\n")
        self.assertEqual(actions(manager.preview()), ("start",))

    def test_generic_runtime_drop_in_cannot_reset_the_install_alias_list(self):
        manager = UnitFiles(self.root)
        generic = self.change("service.d")
        generic.write_text("[Install]\nAlso=unrelated.service\n")
        self.assertIn("enable", actions(manager.preview()))
        manager.main.write_text("[Install]\nAlias=display-manager.service\n")
        generic.write_text("[Install]\nAlias=\n")
        self.assertEqual(actions(manager.preview()), ("start",))

    def test_install_does_not_edit_a_different_on_disk_unit_before_reload(self):
        manager = UnitFiles(self.root, running=True)
        config = self.root / "etc"
        config.mkdir()
        manager.roots.insert(0, str(config))
        before = manager.preview()
        self.assertIn("enable", actions(before))
        (config / manager.name).write_text("[Install]\nAlso=other.service\n")
        with self.assertRaises(Refused):
            manager.perform(before, "enable")
        self.assertNotIn("enable", actions(manager.preview()))
        self.assertEqual(manager.sent, [])

    def test_unreadable_alias_target_cancels_confirmation(self):
        manager = UnitFiles(self.root)
        (self.root / "worker.service").symlink_to(manager.main.name)
        preview = manager.preview()
        self.assertIn("start", actions(preview))
        with patch("service_config.os.readlink", side_effect=PermissionError):
            with self.assertRaises(Refused):
                manager.perform(preview, "start")
            self.assertFalse(actions(manager.preview()))
        self.assertEqual(manager.sent, [])

    def test_instance_checks_template_configuration(self):
        manager = UnitFiles(self.root, name="worker@sample.service")
        before = manager.preview()
        self.change("worker@.service.d")
        with self.assertRaises(Refused):
            manager.perform(before, "enable")
        self.assertEqual(manager.sent, [])

    def test_reloaded_service_rejects_replaced_or_removed_drop_in(self):
        manager = UnitFiles(self.root, running=True)
        drop = self.change("example-worker.service.d")
        manager.paths = [drop]
        before = manager.preview()
        self.assertIn("restart", actions(before))
        replacement = self.change("unrelated.service.d", "44")
        os.utime(replacement, ns=(drop.stat().st_atime_ns, drop.stat().st_mtime_ns))
        os.replace(replacement, drop)
        with self.assertRaises(Refused):
            manager.perform(before, "restart")
        refreshed = manager.preview()
        drop.unlink()
        manager.paths.clear()
        with self.assertRaises(Refused):
            manager.perform(refreshed, "restart")
        self.assertEqual(manager.sent, [])

    def test_manager_reported_drop_in_outside_the_named_directory_is_checked(self):
        manager = UnitFiles(self.root, running=True)
        drop = self.change("another-alias.service.d")
        manager.paths = [drop]
        before = manager.preview()
        drop.write_text("[Service]\nRuntimeMaxSec=120\n")
        with self.assertRaises(Refused):
            manager.perform(before, "stop")
        self.assertEqual(manager.sent, [])

    def test_unrelated_edits_do_not_cancel_a_valid_confirmation(self):
        manager = UnitFiles(self.root)
        before = manager.preview()
        self.change("something-else.service.d")
        (self.root / "example-worker.service.d").mkdir()
        (self.root / "example-worker.service.d" / "notes.txt").write_text("ignored")
        manager.perform(before, "start")
        self.assertEqual(manager.sent, ["StartUnit"])

    def test_unverifiable_drop_ins_leave_the_service_read_only(self):
        manager = UnitFiles(self.root, running=True)
        folder = self.root / (manager.name + ".d")
        folder.mkdir()
        bad = folder / "wrong.conf"
        bad.mkdir()
        self.assertFalse(actions(manager.preview()))
        bad.rmdir()
        manager.paths = [bad]
        self.assertFalse(actions(manager.preview()))
        manager.paths = []
        self.assertIn("restart", actions(manager.preview()))

    def test_changed_contents_with_preserved_size_and_mtime_expire_the_preview(self):
        manager = UnitFiles(self.root)
        before = manager.preview()
        previous = manager.main.stat()
        manager.main.write_text("[Service]\nExecStart=/usr/bin/echo\n")
        os.utime(manager.main, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertEqual(manager.main.stat().st_size, previous.st_size)
        with self.assertRaises(Refused):
            manager.perform(before, "start")
        self.assertEqual(manager.sent, [])

    def test_confirmation_fingerprint_does_not_contain_configuration_contents(self):
        manager = UnitFiles(self.root)
        self.change("example-worker.service.d", "sensitive-test-value")
        preview = manager.preview()
        self.assertIn("enable", actions(preview))
        self.assertNotIn("sensitive-test-value", json.dumps(preview))

    def test_over_budget_configuration_is_read_only(self):
        manager = UnitFiles(self.root)
        manager.main.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
        self.assertFalse(actions(manager.preview()))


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
