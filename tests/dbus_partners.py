"""Proposed protocol example. Run only on a new, private session bus."""

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

if os.environ.get("SKY_TEST_SESSION") != "isolated" or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
    raise SystemExit("Use SKY_TEST_SESSION=isolated dbus-run-session on a dedicated test desktop")

BASE = (
    Path("/usr/lib/sky-insight")
    if "--installed" in sys.argv
    else Path(__file__).resolve().parents[1] / "ui"
)
sys.path.insert(0, str(BASE))
from details import observed_identity
from gi.repository import Gio, GLib
from partner_job import display_identity, respond
from partners import INTERFACE, PATH, provider

GENERATION = "018390ab" * 4
SYNTHETIC = "--synthetic-display" in sys.argv
METHODS = {
    "GetCapabilities": ((), ("u", "s", "t", "t", "as")),
    "ListWindows": (("s",), ("a(ssuusbut)",)),
    "ListTasks": (("s",), ("a(ssuttt)",)),
    "ListModules": (("s",), ("a(ssss)",)),
    "LocateWindow": (("s", "s"), ("b",)),
    "ShowModule": (("s", "s"), ("b",)),
}


def interface():
    xml = [f'<node><interface name="{INTERFACE}">']
    for method, (inputs, outputs) in METHODS.items():
        xml.append(f'<method name="{method}">')
        for direction, types in (("in", inputs), ("out", outputs)):
            xml.extend(f'<arg direction="{direction}" type="{t}"/>' for t in types)
        xml.append("</method>")
    xml.append("</interface></node>")
    return Gio.DBusNodeInfo.new_for_xml("".join(xml))


def serve(kind, mode):
    spec = provider(kind)
    dbus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    assert dbus.get_unique_name() != ":1.0", "First start the private test controller"
    _, pid, start = observed_identity(os.getpid())
    dev, inode = (11, 23) if SYNTHETIC else display_identity()
    rows = {
        "mirror": [
            ("win-1", "org.example.Twin", 0, 1, "card-1", True, pid, start),
            ("win-2", "org.example.Twin", 0, 2, "card-2", False, pid, start),
        ],
        "modules": [("raster", "1.0", "system", "active")],
        "gallery": [("task-1", "export", pid, start, 3, 4)],
        "harbor": [("task-1", "copy", pid, start, 3, 4)],
    }[kind]
    actions = [spec.read] + ([spec.navigate] if spec.navigate else [])

    def handle(_bus, _sender, _path, _iface, method, params, invocation):
        args = params.unpack()
        if mode == "denied":
            invocation.return_dbus_error("org.freedesktop.DBus.Error.AccessDenied", "private error")
            return
        if method == "GetCapabilities":
            output = (2 if mode == "future" else 1, GENERATION, dev, inode + int(mode == "other"), actions)
        elif args[0] != GENERATION:
            invocation.return_dbus_error(INTERFACE + ".Expired", "expired")
            return
        elif method == spec.method:
            if mode == "slow":
                return
            if mode == "large":
                output = (
                    [("win-" + str(n), "x" * 110, 0, 1, "card", False, pid, start) for n in range(3000)],
                )
            else:
                output = (rows,)
        elif method == spec.action and args[1] in {row[0] for row in rows}:
            print(method, args[1], flush=True)
            if mode == "late":
                return
            output = (True,)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", "unsupported")
            return
        signature = "(" + "".join(METHODS[method][1]) + ")"
        invocation.return_value(GLib.Variant(signature, output))

    info = interface()
    dbus.register_object(PATH, info.interfaces[0], handle, None, None)
    answer = dbus.call_sync(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "RequestName",
        GLib.Variant("(su)", (spec.destination, 4)),
        None,
        Gio.DBusCallFlags.NO_AUTO_START,
        1200,
        None,
    )
    assert answer.unpack() == (1,)
    print("ready", flush=True)
    loop = GLib.MainLoop()
    GLib.timeout_add_seconds(40, lambda: loop.quit() or False)
    loop.run()


@contextlib.contextmanager
def fixture(kind="mirror", mode="normal", expected=()):
    cmd = [sys.executable, "-Bu", __file__, "--serve", kind, mode]
    cmd += [arg for arg in sys.argv if arg in ("--installed", "--synthetic-display")]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout.readline().strip() == "ready"
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=4)
            actual = proc.stdout.read().splitlines()
            assert actual == list(expected), (actual, expected)


def query(kind, selection=None):
    request = {"provider": kind}
    if selection:
        request["selection"] = selection
    start = time.monotonic()
    if SYNTHETIC:
        with patch("partner_job.display_identity", return_value=(11, 23)):
            result = respond(request)
    else:
        completed = subprocess.run(
            [sys.executable, "-IB", str(BASE / "partner_job.py")],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            check=True,
            timeout=4,
        )
        result = json.loads(completed.stdout)
    elapsed = time.monotonic() - start
    print(
        "reply",
        kind,
        "manual" if selection else "read",
        result.get("error", "ok"),
        round(elapsed, 3),
        flush=True,
    )
    assert elapsed < 3 and "private error" not in str(result)
    return result


def select(kind):
    data = query(kind)
    return {"session": data["session"], "at_ms": data["at_ms"], "item": data["items"][-1]}


def check():
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    assert connection.get_unique_name() == ":1.0", "This must be an unused private bus"
    assert "没有运行" in query("mirror")["error"]
    with fixture(expected=["LocateWindow win-2"]):
        selection = select("mirror")
        assert query("mirror", selection)["opened"]
    with fixture():
        assert "变化" in query("mirror", selection)["error"]
    for mode, reason in (
        ("future", "版本"),
        ("other", "会话"),
        ("denied", "拒绝"),
        ("large", "过大"),
        ("slow", "超时"),
    ):
        with fixture(mode=mode):
            assert reason in query("mirror")["error"]
    with fixture(mode="late", expected=["LocateWindow win-2"]):
        assert "不会自动重试" in query("mirror", select("mirror"))["error"]
    with fixture(kind="modules", expected=["ShowModule raster"]):
        assert query("modules", select("modules"))["opened"]
    for kind in ("harbor", "gallery"):
        with fixture(kind=kind):
            assert select(kind)["item"]["total"] == 4
    print("PASS session protocol fixtures, display", "synthetic" if SYNTHETIC else "Wayland")


if __name__ == "__main__":
    if "--serve" in sys.argv:
        serve(sys.argv[2], sys.argv[3])
    else:
        check()
