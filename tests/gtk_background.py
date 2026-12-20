"""Background lifecycle on a dedicated desktop with its own session bus."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from unittest.mock import patch

installed = "--installed" in sys.argv
if installed:
    if not Path("/dev/virtio-ports/sky.results").exists() or os.environ.get("WLR_BACKENDS") != "headless":
        raise SystemExit("Use a disposable headless Arch guest")
    directory = Path("/usr/lib/sky-insight")
    command = ["/usr/bin/sky-insight"]
elif os.environ.get("DISPLAY") and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]:
    directory = Path(__file__).resolve().parents[1] / "ui"
    command = [sys.executable, "-B", str(directory / "main.py")]
else:
    raise SystemExit("Use a dedicated display")
if os.environ.get("SKY_TEST_SESSION") != "isolated" or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
    raise SystemExit("Use a private dbus-run-session")
sys.path.insert(0, str(directory))


def wait(predicate, reason):
    for _ in range(190):
        if predicate():
            return
        yield 50
    raise AssertionError(reason)


def steps():
    yield from wait(lambda: app.window and app.table.frame, "no frame")
    assert app.get_dbus_connection() and not app.get_is_remote()
    app.open_page("record")
    controls = app.record.background
    assert not app.keep and controls.toggle.get_sensitive()
    controls.toggle.emit("clicked")
    yield 300
    assert app.record.confirmation
    app.record.confirmation.cancel()
    yield from wait(lambda: not app.record.confirmation, "cancel failed")
    assert not app.keep
    print("PASS foreground-only default and cancellation", flush=True)
    if installed:
        yield from wait(lambda: controls.startup.get_sensitive(), "login controls unavailable")
        assert not controls.at_login
        controls.startup.emit("clicked")
        yield 400
        writer = subprocess.Popen(["wtype", "-s", "160", "-k", "Tab", "-s", "170", "-k", "Return"])
        yield from wait(lambda: writer.poll() is not None and controls.at_login, "login was not enabled")
        assert writer.returncode == 0 and controls.login.active()
        controls.startup.emit("clicked")
        yield from wait(lambda: not controls.at_login and controls.startup.get_sensitive(), "login not disabled")
        assert not controls.login.active()
        print("PASS login opt-in is separate and reversible", flush=True)
        controls.toggle.emit("clicked")
        yield 400
        writer = subprocess.Popen(["wtype", "-s", "160", "-k", "Tab", "-s", "170", "-k", "Return"])
        yield from wait(lambda: writer.poll() is not None and app.keep, "no confirmation")
        assert writer.returncode == 0
    else:
        controls.enable()
    app.record.interval.set_selected(1)
    app.record.retention.set_selected(1)
    # Linux permits invisible characters in the kernel name of a process.
    # Keep this test instance in the ring even when other tasks are busier.
    key = next(k for k in app.table.live if k[1] == os.getpid())
    app.table.pins.add(key)
    Path("/proc/self/comm").write_text("si\u00a0test\u200b")
    yield from wait(
        lambda: any(
            row.pinned and row.key(point.boot) == key and row.name == "si test�"
            for point in app.timeline.points
            for row in point.tasks
        ),
        "nonprinting label not safely recorded",
    )
    assert app.table.live[key]["name"] == "si\u00a0test\u200b"
    print("PASS retained an unusual live label without changing the selected identity", flush=True)
    yield from wait(lambda: len(app.timeline.points) >= 4, "history not seeded")
    assert app.keep
    print("PASS confirmed background option and original foreground history", flush=True)
    if "--disconnect" in sys.argv:
        for target, failure in (
            ("memory_session.MemorySession", MemoryError),
            ("threading.Thread.start", RuntimeError),
            ("memory_session.MemorySession.seal", OverflowError),
        ):
            prior = app.timeline.points[-1].key
            with patch(target, side_effect=failure):
                app.begin_transfer()
                yield from wait(lambda: not app.transferring, "handoff did not recover")
            assert app.keep and app.window.get_sensitive() and app.transfer is None
            assert "仍在继续" in controls.status.get_text()
            yield from wait(lambda key=prior: app.timeline.points[-1].key != key, "sampling did not resume")
        print("PASS transfer setup and seal failures keep the foreground responsive", flush=True)
    app.window.close()


def advance(iterator):
    try:
        GLib.timeout_add(next(iterator), advance, iterator)
    except StopIteration:
        pass
    except Exception:
        errors.append(traceback.format_exc())
        app.quit()
        raise
    return False


if "--fixture" in sys.argv:
    from main import GLib, Monitor
    from memory_session import switch

    app = Monitor()
    errors = []
    GLib.timeout_add(80, advance, steps())
    code = app.run(["background-check"])
    if errors:
        raise AssertionError(errors)
    assert not code and not app.feed and not app.timeline.points and app.transfer is not None
    switch(app.transfer, background=True)


def cli(*args):
    return subprocess.check_output([*command, *args], timeout=8, text=True).strip()


def wait_status(value):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        status = cli("--background-status")
        if value in status:
            print(status, flush=True)
            match = re.search(r"(\d+) 个采样点", status)
            return int(match[1]) if match else 0
        time.sleep(.2)
    raise AssertionError((value, status))


def disconnect(proc):
    # A pidfd pins the one engine owned by this fixture in the disposable guest.
    assert installed and os.geteuid() != 0 and proc.poll() is None
    children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
    child, = children.read_text().split()
    fd = os.pidfd_open(int(child))
    try:
        assert proc.poll() is None and children.read_text().split() == [child]
        assert Path(f"/proc/{child}/exe").samefile(directory / "sky-insight-engine")
        assert Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")[1:] == [b"--stream", b""]
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)
    kept = wait_status("后台采样已过期")
    missing = subprocess.run([*command, "--sampling-status"], capture_output=True, timeout=5, check=False)
    assert missing.returncode == 1 and "尚无有效采样状态" in missing.stdout.decode()
    assert proc.poll() is None and not children.read_text().strip()
    assert kept > 0
    print("PASS disconnected sampler no longer reports live data, history retained", kept, flush=True)
    return kept


def fixture():
    proc = subprocess.Popen([sys.executable, "-Bu", *sys.argv, "--fixture"])
    try:
        before = wait_status("后台记录中")
        assert before >= 4
        assert "libgtk-4" not in Path(f"/proc/{proc.pid}/maps").read_text()
        time.sleep(2.5)
        during = wait_status("后台记录中")
        assert during >= before + 3, (before, during)
        data = json.loads(cli("--sampling-status"))
        assert data["history_points"] >= during and data["delivered"] >= 3
        assert data["period_ms"] == 500 and data["retention_minutes"] == 30
        assert data["engine_backlog"] <= 1 and data["view_backlog"] <= 1
        assert data["archive_depth"] == data["archive_capacity"] == 0
        print("PASS background sampler counters", data, flush=True)
        children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
        assert len(children) == 1, children
        pss = sum(int(next(s for s in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines()
                           if s.startswith("Pss:")).split()[1]) for pid in [proc.pid, *children])
        print("PASS one sampler, no GTK mappings, short-run PSS KiB", pss, flush=True)
        if installed and "--disconnect" in sys.argv:
            kept = disconnect(proc)
            assert kept >= during
            during = kept
        cli()
        reopened = wait_status("已允许本次关窗后记录")
        assert reopened >= during
        print("PASS foreground and background history in the reopened window", flush=True)
        time.sleep(.8)
        stats = json.loads(cli("--sampling-status"))
        assert stats["history_points"] >= during and stats["gaps"] >= 2
        print("PASS resumed sampler counters", stats, flush=True)
        if installed:
            subprocess.run(["grim", "background-reopen.png"], timeout=6, check=True)
            subprocess.run(["wtype", "-s", "190", "-M", "ctrl", "-s", "120", "-k", "q",
                            "-s", "100", "-m", "ctrl"], check=True, timeout=4)
        else:
            subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "Sky Insight",
                            "windowfocus"], check=True, timeout=4)
            subprocess.run(["xdotool", "key", "ctrl+q"], check=True, timeout=4)
        assert proc.wait(timeout=8) == 0
        wait_status("没有运行")
        print("PASS complete keyboard exit while background authorized", flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=4)


with tempfile.TemporaryDirectory() as temp:
    os.environ["XDG_CONFIG_HOME"] = temp
    wait_status("没有运行")
    absent = subprocess.run([*command, "--sampling-status"], capture_output=True, timeout=5, check=False)
    assert absent.returncode == 1 and "没有运行" in absent.stdout.decode()
    wait_status("没有运行")
    fixture()
    assert not list(Path(temp).glob("**/samples.sqlite3"))
    with subprocess.Popen([sys.executable, "-Bu", *sys.argv, "--fixture"]) as other:
        try:
            wait_status("后台记录中")
            if installed and "--disconnect" in sys.argv:
                disconnect(other)
            cli("--stop-background")
            assert other.wait(timeout=8) == 0
            wait_status("没有运行")
            print("PASS separate background stop without starting another UI", flush=True)
        finally:
            if other.poll() is None:
                other.terminate()
