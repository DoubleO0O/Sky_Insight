"""Short-lived same-user session client for the optional Sky interface."""

import json
import os
import resource
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from details import boot_id
from partners import INTERFACE, INVALID, PATH, Refused, exchange, provider

BUS = "org.freedesktop.DBus"
BUS_PATH = "/org/freedesktop/DBus"
MAX_REPLY = 256 * 1024
UNCERTAIN = "无法确认定位结果，请先查看桌面。不会自动重试。"


def display_identity():
    name = os.environ.get("WAYLAND_DISPLAY")
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not name or not base or not os.path.isabs(base) or os.environ.get("WAYLAND_SOCKET"):
        raise Refused("无法核对当前 Wayland 会话，联动未启用")
    folder = Path(base)
    target = Path(name) if Path(name).is_absolute() else folder / name
    try:
        info = folder.lstat()
        node = target.lstat()
    except OSError as exc:
        raise Refused("当前 Wayland 会话已断开") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
        or not stat.S_ISSOCK(node.st_mode)
        or info.st_uid != os.geteuid()
        or node.st_uid != info.st_uid
        or target.parent != folder
    ):
        raise Refused("无法确认本地会话的所有者")
    return node.st_dev, node.st_ino


class Connection:
    def __init__(self, kind):
        from gi.repository import Gio, GLib

        self.spec = provider(kind)
        self.gio, self.glib = Gio, GLib
        self.deadline = time.monotonic() + 2.1
        self.dispatched = False
        self.owner = None
        display_identity()
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        if not address:
            address = "unix:path=" + str(Path(os.environ["XDG_RUNTIME_DIR"]) / "bus")
        if ";" in address or not address.startswith(("unix:path=", "unix:abstract=")):
            raise Refused("没有可核对的本地用户会话总线")
        flags = (
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        )
        self.bus = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
        self.bus.set_exit_on_close(False)

    def invoke(self, dest, path, interface, method, signature, args, reply):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError
        result = self.bus.call_sync(
            dest,
            path,
            interface,
            method,
            self.glib.Variant(signature, args) if signature else None,
            self.glib.VariantType.new(reply),
            self.gio.DBusCallFlags.NO_AUTO_START,
            min(950, remaining),
            None,
        )
        if result.get_size() > MAX_REPLY:
            raise Refused(INVALID)
        return result.unpack()

    def check(self):
        guid = self.bus.get_guid()
        (owner,) = self.invoke(BUS, BUS_PATH, BUS, "GetNameOwner", "(s)", (self.spec.destination,), "(s)")
        if (
            not guid
            or not self.gio.dbus_is_unique_name(owner)
            or (self.owner is not None and owner != self.owner)
        ):
            raise Refused("会话服务已经更换，请刷新")
        (uid,) = self.invoke(BUS, BUS_PATH, BUS, "GetConnectionUnixUser", "(s)", (owner,), "(u)")
        if uid != os.geteuid():
            raise Refused("仅可查看当前用户的服务")
        self.owner = owner
        return boot_id(), guid, owner, *display_identity()

    def call(self, method, signature, args, reply):
        if self.dispatched or self.owner is None:
            raise Refused("联动请求已结束")
        if method == self.spec.action:
            self.dispatched = True
        return self.invoke(self.owner, PATH, INTERFACE, method, signature, args, reply)


def respond(request):
    from gi.repository import Gio, GLib

    peer = None
    try:
        kind = request["provider"]
        peer = Connection(kind)
        return exchange(peer, kind, request.get("selection"))
    except Refused as exc:
        message = str(exc)
    except GLib.Error as exc:
        code = (Gio.DBusError.get_remote_error(exc) or "").rsplit(".", 1)[-1]
        if code in ("AccessDenied", "AuthFailed", "NotAuthorized"):
            message = "会话服务拒绝了读取或定位请求"
        elif peer and peer.dispatched:
            message = UNCERTAIN
        elif code in ("NameHasNoOwner", "ServiceUnknown", "Disconnected"):
            message = "当前会话没有运行此服务，仍可单独使用天空洞察"
        elif code in ("UnknownInterface", "UnknownMethod", "UnknownObject"):
            message = "已找到应用，但它尚未提供此联动接口"
        elif code in ("NoReply", "Timeout") or exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT):
            message = "联动查询超时，实时监控仍在运行"
        else:
            message = "本地会话服务暂不可用，请稍后刷新"
    except TimeoutError:
        message = UNCERTAIN if peer and peer.dispatched else "联动查询超时，实时监控仍在运行"
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        message = UNCERTAIN if peer and peer.dispatched else "无法核对联动数据，请刷新后重试"
    return {"error": message}


if __name__ == "__main__":
    # Bound an untrusted service's reply even before GLib can unpack it.
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = 384 * 1024**2
    for limit in (soft, hard):
        if limit != resource.RLIM_INFINITY:
            cap = min(cap, limit)
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    print(json.dumps(respond(json.loads(sys.stdin.buffer.read(8193))), ensure_ascii=True))
