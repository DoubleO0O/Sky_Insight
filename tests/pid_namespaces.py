"""Verify PID bindings with two real private namespaces. Never send a signal."""

import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

if (
    sys.flags.optimize
    or os.getpid() != 1
    or not os.getuid()
    or os.getuid() != os.geteuid()
    or os.environ.get("SKY_TEST_SESSION") != "isolated"
):
    raise SystemExit("Use unshare as an ordinary user in a disposable test session.")

root = (
    Path("/usr/lib/sky-insight")
    if "--installed" in sys.argv
    else Path(__file__).resolve().parents[1] / "ui"
)
sys.path.insert(0, str(root))
from actions import PendingAction, Refused, Target, fd_pid, read_identity
from priority import PendingNice

CHILD = """
import os, sys
from pathlib import Path
Path("/proc/self/comm").write_text("si-pid-view")
print(os.getpid(), flush=True)
sys.stdin.readline()
"""


@contextmanager
def child(pid):
    with subprocess.Popen(
        [sys.executable, "-IBuc", CHILD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as worker:
        try:
            assert int(worker.stdout.readline()) == worker.pid == pid
            yield worker
        finally:
            worker.stdin.close()
            assert worker.wait(timeout=3) == 0


def target():
    start, uid, name, _, _ = read_identity(3)
    assert name == "si-pid-view" and os.geteuid() == uid
    return Target(Path("/proc/sys/kernel/random/boot_id").read_text().strip(), 3, start, uid, name)


def listed_pid(fd):
    return fd_pid(Path(f"/proc/self/fdinfo/{fd}").read_text())


def check_outer():
    assert os.readlink("/proc/self") == "1"
    with patch("signal.pidfd_send_signal") as send:
        pending = PendingAction(target(), "pause")
        try:
            assert listed_pid(pending.fd) == 3
            send.assert_called_once_with(pending.fd, 0)
        finally:
            pending.close()
    print("PASS matched PID, cancelled before confirmation", flush=True)
    # Inherit the outer procfs. Inner PID 3 and outer PID 3 are different
    # children that belong exclusively to this test.
    subprocess.run(
        [
            "unshare",
            "--user",
            "--map-current-user",
            "--pid",
            "--fork",
            sys.executable,
            "-IBu",
            __file__,
            *sys.argv[1:],
            "--inner",
        ],
        timeout=15,
        check=True,
    )


def check_inner():
    assert os.readlink("/proc/self") != "1"
    selected = target()
    fd = os.pidfd_open(selected.pid)
    try:
        visible = listed_pid(fd)
        assert visible > 3 and read_identity(visible)[2] == selected.name
    finally:
        os.close(fd)
    with (
        patch("signal.pidfd_send_signal") as send,
        patch("os.setpriority") as change,
        patch("os.pidfd_open", wraps=os.pidfd_open) as acquire,
    ):
        for request in (lambda: PendingAction(selected, "pause"), lambda: PendingNice(selected, 0, 5)):
            try:
                pending = request()
            except Refused as error:
                assert "编号空间" in str(error)
            else:
                pending.close()
                raise AssertionError("A different process reached the confirmation step")
        acquire.assert_not_called()
        send.assert_not_called()
        change.assert_not_called()
    print(f"PASS listed PID 3, handle belongs to listed PID {visible}, both operations refused")


with ExitStack() as stack:
    workers = [stack.enter_context(child(pid)) for pid in (2, 3)]
    if "--inner" in sys.argv:
        check_inner()
    else:
        check_outer()
    assert all(p.poll() is None for p in workers)
