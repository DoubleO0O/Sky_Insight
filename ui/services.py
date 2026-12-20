"""Explicit, single-service management through systemd's local D-Bus API."""

import re
import time
from pathlib import Path

import service_config

DEST = "org.freedesktop.systemd1"
ROOT = "/org/freedesktop/systemd1"
CONTROL = {"start": "StartUnit", "restart": "RestartUnit", "stop": "StopUnit"}
PROTECTED = (
    "systemd",
    "boot",
    "init",
    "user@",
    "user-runtime-dir",
    "dbus",
    "polkit",
    "network",
    "wpa_supplicant",
    "iwd",
    "connman",
    "dhcp",
    "resolved",
    "sshd",
    "getty",
    "serial-getty",
    "console",
    "emergency",
    "rescue",
    "display-manager",
    "gdm",
    "sddm",
    "lightdm",
    "greetd",
    "accounts-daemon",
    "login",
    "pam",
    "udev",
    "lvm",
    "cryptsetup",
    "mdmonitor",
    "multipath",
    "zfs",
    "auditd",
    "firewalld",
    "nftables",
    "iptables",
    "apparmor",
    "selinux",
    "upower",
    "power-profiles-daemon",
    "pipewire",
    "wireplumber",
    "pulseaudio",
    "rtkit",
    "gnome-session",
    "plasma-",
    "xdg-desktop-portal",
    "org.gnome.",
    "org.kde.",
    "sky-mirror",
    "sky_mirror",
    "sky-insight",
    "sky-harbor",
    "sky-gallery",
)
IDENTITY = (
    "name",
    "scope",
    "state",
    "sub",
    "load",
    "file",
    "path",
    "definition",
    "invocation",
    "job",
    "can_start",
    "can_stop",
    "protected",
    "install_blocked",
    "changed",
    "revision",
)


class Refused(Exception):
    """An action is not safe with the available evidence."""


def valid_service(name):
    return (
        isinstance(name, str)
        and len(name) <= 255
        and not name.endswith("@.service")
        and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:@-]*\.service", name) is not None
    )


def safe_install_alias(name, alias, unavailable):
    instance = name.partition("@")[2]
    if instance and alias.endswith("@.service"):
        # systemd instantiates a template alias with the selected instance.
        alias = alias.removesuffix(".service") + instance
    return (
        valid_service(alias)
        and alias.partition("@")[2] == instance
        and not alias.casefold().startswith(PROTECTED)
        and alias not in unavailable
    )


def combine_units(scope, loaded, files):
    items = {}
    for path, mode in files:
        name = path.rsplit("/", 1)[-1]
        if not name.endswith(".service"):
            continue
        items[name] = {
            "scope": scope,
            "name": name,
            "file": mode,
            "state": "inactive",
            "sub": "dead",
            "load": "unloaded",
            "description": "",
            "job": 0,
            "path": "",
            "definition": path,
        }
    for name, description, load, state, sub, following, path, job, _, _ in loaded:
        if not name.endswith(".service"):
            continue
        item = items.setdefault(
            name, {"scope": scope, "name": name, "file": "unknown", "definition": ""}
        )
        item.update(
            state=state, sub=sub, load=load, description=description, job=job, path=path
        )
        if following:
            item["file"] = "alias"
    return sorted(items.values(), key=lambda item: item["name"].casefold())


def actions(item):
    if (
        not item
        or item["scope"] not in ("user", "system")
        or not valid_service(item["name"])
    ):
        return ()
    if (
        item["name"].casefold().startswith(PROTECTED)
        or item.get("protected")
        or item["state"] not in ("active", "inactive", "failed")
        or item["load"] not in ("loaded", "unloaded")
        or item["file"]
        not in ("enabled", "disabled", "static", "indirect", "enabled-runtime")
        or item["job"]
        or item.get("changed")
    ):
        return ()
    allowed = []
    if item["state"] == "active":
        if item["can_stop"]:
            allowed.append("stop")
            if item["can_start"]:
                allowed.append("restart")
    elif item["can_start"]:
        allowed.append("start")
    if item.get("install_blocked"):
        return tuple(allowed)
    if item["file"] == "disabled":
        allowed.append("enable")
    elif item["file"] == "enabled":
        allowed.append("disable")
    return tuple(allowed)


class Manager:
    def __init__(self, scope):
        from gi.repository import Gio, GLib

        if scope not in ("user", "system"):
            raise Refused("无效的服务范围")
        self.scope = scope
        self.gio, self.glib = Gio, GLib
        kind = Gio.BusType.SESSION if scope == "user" else Gio.BusType.SYSTEM
        self.bus = Gio.bus_get_sync(kind, None)
        self.owner = self._manager_owner()

    def _manager_owner(self):
        # A fresh login can open the bus before the user manager acquires
        # its name. Retry this read alone, never a submitted operation.
        deadline = time.monotonic() + 1.8
        delays = iter((0.025, 0.05, 0.1, 0.2, 0.4))
        while True:
            try:
                return self.bus.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetNameOwner",
                    self.glib.Variant("(s)", (DEST,)),
                    None,
                    self.gio.DBusCallFlags.NONE,
                    max(1, int((deadline - time.monotonic()) * 1000)),
                    None,
                ).unpack()[0]
            except self.glib.Error as exc:
                delay = next(delays, None)
                if (
                    self.scope != "user"
                    or self.gio.DBusError.get_remote_error(exc)
                    != "org.freedesktop.DBus.Error.NameHasNoOwner"
                    or delay is None
                    or time.monotonic() + delay >= deadline
                ):
                    raise
                time.sleep(delay)

    def call(
        self,
        method,
        signature,
        args,
        *,
        path=ROOT,
        interface=DEST + ".Manager",
        interactive=False,
    ):
        flags = self.gio.DBusCallFlags.NO_AUTO_START
        if interactive:
            flags |= self.gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION
        return self.bus.call_sync(
            self.owner,
            path,
            interface,
            method,
            self.glib.Variant(signature, args),
            None,
            flags,
            30000 if interactive else 2000,
            None,
        ).unpack()

    def list(self, pattern="*.service"):
        loaded = self.call("ListUnitsByPatterns", "(asas)", ([], [pattern]))[0]
        files = self.call("ListUnitFilesByPatterns", "(asas)", ([], [pattern]))[0]
        return combine_units(self.scope, loaded, files)

    def detail(self, name):
        if not valid_service(name):
            raise Refused("此服务名仅可在列表中查看")
        item = next((r for r in self.list(name) if r["name"] == name), None)
        if not item:
            raise Refused("服务已消失或已更名，请重新载入")
        item.update(
            invocation=[],
            can_start=True,
            can_stop=False,
            changed=False,
            result="",
            status=None,
        )
        names = [name]
        loaded = []
        if item["path"]:

            def get(key, group="Unit"):
                return self.call(
                    "Get",
                    "(ss)",
                    (DEST + "." + group, key),
                    path=item["path"],
                    interface="org.freedesktop.DBus.Properties",
                )[0]

            if get("Id") != name:
                raise Refused("服务别名指向了其他单元，操作已禁用")
            names = get("Names")
            loaded = get("DropInPaths")
            item.update(
                invocation=get("InvocationID"),
                definition=get("FragmentPath"),
                can_start=get("CanStart") and not get("RefuseManualStart"),
                can_stop=get("CanStop") and not get("RefuseManualStop"),
                changed=get("NeedDaemonReload"),
                result=get("Result", "Service"),
                status=get("ExecMainStatus", "Service"),
            )
        # Unique names can recur on a new bus within the same boot.
        revision = [
            self.bus.get_guid(),
            self.owner,
            Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        ]
        try:
            if name not in names:
                raise ValueError("unit identity unavailable")
            roots = self.call(
                "Get",
                "(ss)",
                (DEST + ".Manager", "UnitPath"),
                interface="org.freedesktop.DBus.Properties",
            )[0]
            aliases, unavailable, primary = service_config.unit_aliases(
                roots, name, names
            )
            item["protected"] = any(
                unit.casefold().startswith(PROTECTED) for unit in (*names, *aliases)
            )
            digest, proposed = service_config.revision(
                item["definition"], roots, name, names, loaded, aliases
            )
            revision.append(digest)
            item["install_blocked"] = (
                proposed is None
                or primary is None
                or not primary.samefile(item["definition"])
                or any(
                    not safe_install_alias(name, alias, unavailable)
                    for alias in proposed
                )
            )
        except (OSError, ValueError):
            item["changed"] = True
        item["revision"] = revision
        return item

    def perform(self, expected, action):
        if action not in actions(expected) or expected["scope"] != self.scope:
            raise Refused("系统关键服务、状态不稳定或不支持此操作")
        name = expected["name"]
        now = self.detail(name)
        if any(
            now.get(key) != expected.get(key) for key in IDENTITY
        ) or action not in actions(now):
            raise Refused("目标、配置或状态已经变化，请重新选择后确认")
        if action in CONTROL:
            self.call(CONTROL[action], "(ss)", (name, "fail"), interactive=True)
        elif action == "enable":
            self.call(
                "EnableUnitFiles", "(asbb)", ([name], False, False), interactive=True
            )
        else:
            self.call("DisableUnitFiles", "(asb)", ([name], False), interactive=True)
        # A job path only acknowledges submission. Show the observed state,
        # including failed starts and services that take longer to settle.
        deadline = time.monotonic() + 3
        while True:
            readback = self.detail(name)
            if not readback["job"] or time.monotonic() >= deadline:
                return readback
            time.sleep(0.15)
