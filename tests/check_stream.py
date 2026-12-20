"""Check both real engine streams through the same GLib dispatch path as GTK."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from feed import Feed, GLib, fresh


def check(emergency):
    mode = "emergency" if emergency else "normal"
    loop = GLib.MainLoop()
    received = []
    errors = []

    def accept(frame):
        if "error" in frame:
            errors.append("sampling failed")
        elif not fresh(frame["elapsed_ms"], 1000):
            errors.append("stale frame")
        elif not any(row["pid"] == os.getpid() for row in frame["processes"]):
            errors.append("the observer is missing from the live list")
        elif (frame["system"] is None) != emergency:
            errors.append("wrong sampling mode")
        else:
            received.append(frame["sequence"])
        if errors or len(received) == 2:
            loop.quit()

    def timed_out():
        errors.append("stream timed out")
        loop.quit()
        return GLib.SOURCE_REMOVE

    feed = Feed(accept, emergency=emergency)
    timeout = GLib.timeout_add_seconds(15, timed_out)
    try:
        loop.run()
    finally:
        if "stream timed out" not in errors:
            GLib.source_remove(timeout)
        feed.close()
    if errors or len(received) != 2 or received[0] >= received[1] or feed.child.poll() != 0:
        raise RuntimeError(f"{mode} stream failed, {errors}, exit={feed.child.poll()}")
    print(f"PASS {mode} stream, two live snapshots and clean exit")


if __name__ == "__main__":
    check(False)
    check(True)
