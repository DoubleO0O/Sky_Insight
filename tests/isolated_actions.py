"""Run only in a disposable PID namespace, as the dedicated ordinary user."""
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from actions import PendingAction, Target, Refused, read_identity


def target(process):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    start, uid, name, _, _ = read_identity(process.pid)
    return Target(boot, process.pid, start, uid, name)


def same_name_child():
    code = """import signal,sys
from pathlib import Path
Path('/proc/self/comm').write_text('si-check')
signal.signal(signal.SIGINT,lambda *_:sys.exit(0))
print('ready',flush=True)
sys.stdin.readline()
"""
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "ready"
    return child


def run():
    if os.geteuid() == 0 or os.getpid() != 1 or os.environ.get("SKY_ISOLATED_ACTIONS") != "yes":
        raise SystemExit("requires explicit disposable PID namespace with test runner as PID 1")
    a, b = same_name_child(), same_name_child()
    try:
        t = target(a)
        assert t.name == target(b).name and t.pid != b.pid
        with_error = Target(t.boot, t.pid, t.start + 1, t.uid, t.name)
        try:
            PendingAction(with_error, "kill")
            raise AssertionError("wrong start time accepted")
        except Refused:
            pass
        cancelled = PendingAction(t, "terminate")
        cancelled.close()
        try:
            cancelled.confirm()
            raise AssertionError("cancelled action executed")
        except Refused:
            pass
        assert a.poll() is None and b.poll() is None
        print("PASS identity mismatch and cancellation")
        print(PendingAction(t, "pause").confirm())
        assert read_identity(a.pid)[3] == "T"
        assert read_identity(b.pid)[3] != "T"
        print(PendingAction(t, "resume").confirm())
        assert read_identity(a.pid)[3] != "T"
        stale = PendingAction(t, "kill")
        print(PendingAction(t, "interrupt").confirm())
        assert a.wait(timeout=2) == 0
        try:
            stale.confirm()
            raise AssertionError("post-exit signal accepted")
        except Refused:
            pass
        assert b.poll() is None
        print("PASS post-exit refusal and same-name isolation")
        print(PendingAction(target(b), "terminate").confirm())
        assert b.wait(timeout=2) == -15
        c = same_name_child()
        try:
            print(PendingAction(target(c), "kill").confirm())
            assert c.wait(timeout=2) == -9
        finally:
            c.stdin.close()
        print("PASS interrupt, terminate, force, suspend and resume")
    finally:
        for p in (a, b):
            p.stdin.close()
            p.stdout.close()


if __name__ == "__main__":
    run()
