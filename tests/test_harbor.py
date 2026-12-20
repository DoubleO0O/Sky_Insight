"""File navigation must reach one verified process in the current login."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))

import harbor
from details import Changed
from partners import Refused


class Peer:
    def __init__(self, manager=None):
        self.spec = SimpleNamespace(destination="io.github.DoubleO0O.SkyHarbor")
        self.owner = ":1.8"
        self.manager = manager
        self.dispatched = False
        self.sent = []
        self.check = Mock(return_value=("boot", "bus", self.owner, 1, 123))
        self.active = True

    def invoke(self, dest, path, interface, method, signature, args, reply):
        if method == "NameHasOwner":
            return (self.manager is not None if args[0] == harbor.MANAGER else self.active,)
        if method == "GetNameOwner" and args == (harbor.MANAGER,):
            return (self.manager,)
        if method not in ("ShowItems", "CommandLine"):
            raise AssertionError(method)
        self.sent.append((dest, path, interface, method, signature, args, reply))
        return () if method == "ShowItems" else (0,)


class NavigationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "测试 #资料 100%.txt"
        self.path.write_text("sample")
        info = self.path.stat()
        self.record = {"path": str(self.path), "device": info.st_dev, "inode": info.st_ino}
        self.binary = os.stat("/proc/self/exe")
        self.fd = os.pidfd_open(os.getpid())
        self.addCleanup(os.close, self.fd)
        self.credentials = self.enterContext(patch.object(harbor, "credentials"))
        self.credentials.return_value.__enter__.return_value = self.fd, os.getpid()
        self.login = self.enterContext(patch.object(harbor, "login_for", return_value="first"))
        self.enterContext(patch.object(harbor, "installed", return_value=self.binary))
        self.method = self.enterContext(patch.object(harbor, "require_method"))
        self.peer = Peer()

    def select(self):
        harbor.select_file(self.peer, None, self.record, self.binary)

    def test_another_login_is_refused_before_negotiating(self):
        self.login.side_effect = ["here", "other"]
        with self.assertRaisesRegex(Refused, "另一次登录"):
            self.select()
        self.method.assert_not_called()
        self.assertFalse(self.peer.sent)

    def test_changing_login_after_negotiation_never_receives_the_path(self):
        self.login.side_effect = ["here", "here", "here", "other"]
        with self.assertRaises(Refused):
            self.select()
        self.assertFalse(self.peer.sent)

    def test_manager_must_own_the_very_same_connection(self):
        self.peer.manager = self.peer.owner
        self.select()
        ((dest, _, interface, method, signature, args, _),) = self.peer.sent
        self.assertEqual(
            (dest, interface, method, signature), (":1.8", harbor.MANAGER, "ShowItems", "(ass)")
        )
        self.assertEqual(args, ([self.path.as_uri()], ""))

    def test_unrelated_file_manager_is_never_sent_the_selection(self):
        self.peer.manager = ":1.9"
        self.select()
        ((dest, _, interface, method, signature, args, _),) = self.peer.sent
        self.assertEqual((dest, interface, method), (":1.8", "org.gtk.Application", "CommandLine"))
        self.assertEqual(signature, "(oaaya{sv})")
        self.assertEqual(args[1][1:], [b"--select\0", b"--\0", self.path.as_uri().encode() + b"\0"])
        self.assertEqual(args[2], {})

    def test_a_new_process_starts_without_the_file_argument(self):
        self.peer.active = False

        def start(*args, **kwargs):
            self.peer.active = True
            self.assertEqual(args, ([harbor.PROGRAM],))
            self.assertEqual(kwargs["cwd"], "/")
            self.assertNotIn(str(self.path), repr(kwargs))

        with patch.object(harbor.subprocess, "Popen", side_effect=start) as run:
            self.select()
        run.assert_called_once()
        self.assertEqual(len(self.peer.sent), 1)

    def test_owner_change_or_recreated_display_cancels_before_send(self):
        self.peer.check.side_effect = [("bus", ":1.8", 123), ("bus", ":1.8", 124)]
        with self.assertRaises(Refused):
            self.select()
        self.assertFalse(self.peer.sent)

    def test_file_replaced_during_negotiation_is_rechecked(self):
        def replace(*_):
            self.path.rename(self.path.with_suffix(".backup"))
            self.path.touch()

        self.method.side_effect = replace
        with self.assertRaises(Changed):
            self.select()
        self.assertFalse(self.peer.sent)

    def test_declining_an_unknown_method_does_not_try_another_route(self):
        self.method.side_effect = Refused(harbor.INCOMPATIBLE)
        with self.assertRaises(Refused):
            self.select()
        self.assertFalse(self.peer.sent)

    def test_a_different_executable_under_the_same_uid_is_rejected(self):
        with self.assertRaises(Refused):
            harbor.select_file(self.peer, None, self.record, self.path.stat())
        self.assertFalse(self.peer.sent)

    def test_the_broker_pid_and_descriptor_must_agree(self):
        self.credentials.return_value.__enter__.return_value = self.fd, os.getpid() + 1
        with self.assertRaises(Refused):
            self.select()
        self.assertFalse(self.peer.sent)

    def test_redirection_cannot_skip_a_replaced_file_manager_owner(self):
        self.peer.manager = self.peer.owner
        self.method.side_effect = lambda *_: setattr(self.peer, "manager", ":1.10")
        with self.assertRaises(Refused):
            self.select()
        self.assertFalse(self.peer.sent)


class CredentialTests(unittest.TestCase):
    def peer(self, fields, fds):
        reply = Mock()
        reply.unpack.return_value = (fields,)
        peer = Mock()
        peer.bus.call_with_unix_fd_list_sync.return_value = reply, fds
        return peer

    def test_missing_handle_invalid_indexes_and_uid_mismatch_fail_closed(self):
        good = {"ProcessID": os.getpid(), "UnixUserID": os.geteuid()}
        fds = Mock()
        fds.get_length.return_value = 1
        for fields in (
            good,
            {**good, "ProcessFD": -1},
            {**good, "ProcessFD": 1},
            {**good, "ProcessFD": False},
            {**good, "ProcessFD": 0, "ProcessID": 0},
            {**good, "ProcessFD": 0, "UnixUserID": os.geteuid() + 1},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaises(Refused),
                harbor.credentials(self.peer(fields, fds)),
            ):
                self.fail("unchecked recipient")
        fds.get.assert_not_called()

    def test_process_handle_is_closed_when_destination_disappears(self):
        fds = Mock()
        fds.get_length.return_value = 1
        fds.get.return_value = os.pidfd_open(os.getpid())
        fields = {"ProcessID": os.getpid(), "UnixUserID": os.geteuid(), "ProcessFD": 0}
        with self.assertRaises(Refused), harbor.credentials(self.peer(fields, fds)) as (fd, pid):
            harbor.check_process(fd, pid, os.stat("/proc/self/exe"))
            raise Refused("destination exited")
        with self.assertRaises(OSError):
            os.fstat(fds.get.return_value)
