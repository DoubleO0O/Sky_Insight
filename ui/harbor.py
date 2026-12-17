"""Send one explicit selection to a verified Harbor instance in this login."""

import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import actions
from details import Changed, verify_path
from partner_job import BUS, BUS_PATH, UNCERTAIN, Connection, display_identity
from partners import Refused

PROGRAM = "/usr/bin/sky-harbor"
MANAGER = "org.freedesktop.FileManager1"
LOGIN = "org.freedesktop.login1"
UNVERIFIED = "无法核对 Harbor 的登录会话，未发送路径。请在同一登录中打开两个应用。"
DIFFERENT = "Harbor 正在另一次登录中运行，未发送路径。请在当前登录中打开 Harbor。"
UNAVAILABLE = "无法核对本次登录中的 Harbor 实例，未发送路径。"
INCOMPATIBLE = "当前 Harbor 未提供兼容的文件定位接口，未发送路径。"


def installed():
    try:
        info = os.stat(PROGRAM)
    except FileNotFoundError:
        raise Refused("尚未安装 Sky Harbor，可在详情中复制文件路径") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid
        or info.st_mode & 0o022
        or not os.access(PROGRAM, os.X_OK)
    ):
        raise Refused(UNAVAILABLE)
    return info


def login_for(system, peer, pid):
    try:
        result = system.call_sync(
            LOGIN,
            "/org/freedesktop/login1",
            LOGIN + ".Manager",
            "GetSessionByPID",
            peer.glib.Variant("(u)", (pid,)),
            peer.glib.VariantType.new("(o)"),
            peer.gio.DBusCallFlags.NO_AUTO_START,
            700,
            None,
        )
    except peer.glib.Error as exc:
        raise Refused(UNVERIFIED) from exc
    (path,) = result.unpack()
    if not path.startswith("/org/freedesktop/login1/session/"):
        raise Refused(UNVERIFIED)
    return path


def check_process(fd, pid, binary):
    # The broker's pidfd identifies the process that opened the connection.
    # Reopening a numeric PID after asking for credentials would lose that link.
    try:
        pinned = actions.fd_pid(Path(f"/proc/self/fdinfo/{fd}").read_text())
        if pinned != pid or actions.exited(fd):
            raise Refused(UNAVAILABLE)
        if not os.path.samestat(binary, os.stat(f"/proc/{pid}/exe")):
            raise Refused(UNAVAILABLE)
    except (OSError, actions.Refused) as exc:
        raise Refused(UNAVAILABLE) from exc


@contextmanager
def credentials(peer):
    reply, descriptors = peer.bus.call_with_unix_fd_list_sync(
        BUS,
        BUS_PATH,
        BUS,
        "GetConnectionCredentials",
        peer.glib.Variant("(s)", (peer.owner,)),
        peer.glib.VariantType.new("(a{sv})"),
        peer.gio.DBusCallFlags.NO_AUTO_START,
        700,
        None,
        None,
    )
    (fields,) = reply.unpack()
    pid = fields.get("ProcessID")
    index = fields.get("ProcessFD")
    if (
        fields.get("UnixUserID") != os.geteuid()
        or type(pid) is not int
        or not 0 < pid < 2**31
        or type(index) is not int
        or descriptors is None
        or not 0 <= index < descriptors.get_length()
    ):
        raise Refused(UNVERIFIED)
    fd = descriptors.get(index)
    try:
        yield fd, pid
    finally:
        os.close(fd)


def has_name(peer, name):
    return peer.invoke(BUS, BUS_PATH, BUS, "NameHasOwner", "(s)", (name,), "(b)")[0]


def start_if_needed(peer):
    if has_name(peer, peer.spec.destination):
        return
    # A normal GApplication launch can forward *all* its arguments to another
    # login on the shared user bus. Never put the selection on that command line.
    subprocess.Popen(
        [PROGRAM],
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    while not has_name(peer, peer.spec.destination):
        time.sleep(0.05)


def route(peer):
    # A different file manager can own FileManager1. Do not replace its
    # registration or send it the path, even if it uses the same account.
    if has_name(peer, MANAGER):
        (owner,) = peer.invoke(BUS, BUS_PATH, BUS, "GetNameOwner", "(s)", (MANAGER,), "(s)")
        if owner == peer.owner:
            return "/org/freedesktop/FileManager1", MANAGER, "ShowItems", "ass", ""
    return "/io/github/DoubleO0O/SkyHarbor", "org.gtk.Application", "CommandLine", "oaaya{sv}", "i"


def require_method(peer, api):
    path, interface, method, inputs, outputs = api
    (xml,) = peer.invoke(
        peer.owner, path, "org.freedesktop.DBus.Introspectable", "Introspect", None, (), "(s)"
    )
    info = peer.gio.DBusNodeInfo.new_for_xml(xml)
    spec = info.lookup_interface(interface)
    call = spec.lookup_method(method) if spec else None
    if (
        not call
        or "".join(arg.signature for arg in call.in_args or ()) != inputs
        or "".join(arg.signature for arg in call.out_args or ()) != outputs
    ):
        raise Refused(INCOMPATIBLE)


def send(peer, api, path):
    dest, interface, method, inputs, outputs = api
    uri = Path(path).as_uri()
    if method == "ShowItems":
        arguments = ([uri], "")
    else:
        # GLib encodes GApplication arguments as nul-terminated byte arrays.
        # No current directory, environment, command text or platform data.
        argv = [os.fsencode(s) + b"\0" for s in (PROGRAM, "--select", "--", uri)]
        arguments = ("/org/gtk/Application/CommandLine", argv, {})
    peer.dispatched = True
    status = peer.invoke(
        peer.owner, dest, interface, method, f"({inputs})", arguments, f"({outputs})"
    )
    if status not in ((), (0,)):
        raise Refused("Harbor 未接受定位请求，请检查版本和文件权限。")


def select_file(peer, system, record, binary):
    login = login_for(system, peer, os.getpid())
    start_if_needed(peer)
    first = peer.check()
    with credentials(peer) as (fd, pid):
        check_process(fd, pid, binary)
        if login_for(system, peer, pid) != login:
            raise Refused(DIFFERENT)
        api = route(peer)
        require_method(peer, api)
        if peer.check() != first or route(peer) != api:
            raise Refused(UNAVAILABLE)
        if login_for(system, peer, os.getpid()) != login or login_for(system, peer, pid) != login:
            raise Refused(DIFFERENT)
        path = verify_path(record)
        check_process(fd, pid, installed())
        send(peer, api, path)


def reveal(record):
    try:
        verify_path(record)
        display_identity()
        binary = installed()
    except (Changed, Refused) as exc:
        return {"error": str(exc)}
    except PermissionError:
        return {"error": "权限不足，无法核对文件"}
    from gi.repository import Gio, GLib

    peer = None
    try:
        peer = Connection("harbor")
        peer.deadline = time.monotonic() + 4
        flags = (
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        )
        system = Gio.DBusConnection.new_for_address_sync(
            "unix:path=/run/dbus/system_bus_socket", flags, None, None
        )
        system.set_exit_on_close(False)
        select_file(peer, system, record, binary)
        return {"accepted": True}
    except (Changed, Refused) as exc:
        return {"error": str(exc)}
    except (OSError, GLib.Error, TypeError, ValueError, OverflowError):
        return {"error": UNCERTAIN if peer and peer.dispatched else UNAVAILABLE}
