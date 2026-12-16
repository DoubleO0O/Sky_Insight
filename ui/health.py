"""Bounded, anonymous sampler counters for the local user's running session."""

import time

from history import TASK_LIMIT

ACTION = "sampling-status"
VERSION = 1
FIELDS = frozenset(
    (
        "version",
        "sequence",
        "delivered",
        "scan_us",
        "window_ms",
        "period_ms",
        "latency_ms",
        "peak_latency_ms",
        "history_points",
        "point_limit",
        "history_tasks",
        "task_limit",
        "retention_minutes",
        "gaps",
        "engine_backlog",
        "view_backlog",
        "peak_engine_backlog",
        "peak_view_backlog",
        "view_dropped",
        "engine_dropped",
        "archive_depth",
        "archive_dropped",
        "archive_capacity",
    )
)


def validate(data):
    """Reject foreign fields and non-numeric data before printing a bus response."""
    return (
        isinstance(data, dict)
        and data.keys() == FIELDS
        and data["version"] == VERSION
        and all(type(v) is int and 0 <= v < 2**64 for v in data.values())
    )


class SamplingCounters:
    def __init__(self):
        self.data = {}

    def observe(self, frame, line, feed, recorder=None, *, now=None):
        if now is None:
            now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
        latency = max(0, now - frame["elapsed_ms"])
        engine = frame.get("engine_backlog", 0)
        view = frame.get("view_backlog", 0)
        prev = self.data
        self.data = {
            "version": VERSION,
            "sequence": frame["sequence"],
            "delivered": prev.get("delivered", 0) + 1,
            "scan_us": frame.get("scan_us", 0),
            "window_ms": frame.get("window_ms") or 0,
            "period_ms": line.expected_ms,
            "latency_ms": latency,
            "peak_latency_ms": max(latency, prev.get("peak_latency_ms", 0)),
            "history_points": len(line.points),
            "point_limit": line.points.maxlen,
            "history_tasks": line.task_count,
            "task_limit": TASK_LIMIT,
            "retention_minutes": line.minutes,
            "gaps": line.gaps,
            "engine_backlog": engine,
            "view_backlog": view,
            "peak_engine_backlog": max(engine, prev.get("peak_engine_backlog", 0)),
            "peak_view_backlog": max(view, prev.get("peak_view_backlog", 0)),
            "engine_dropped": frame.get("dropped", 0),
            "view_dropped": feed.dropped,
            "archive_depth": recorder.queue.qsize() if recorder else 0,
            "archive_capacity": recorder.queue.maxsize if recorder else 0,
            "archive_dropped": recorder.dropped if recorder else 0,
        }
        return self.data


class SamplingStatus:
    def __init__(self, app):
        from gi.repository import Gio, GLib

        self.counters = SamplingCounters()
        self.variant = GLib.Variant
        self.action = Gio.SimpleAction.new_stateful(
            ACTION, None, self.variant("a{st}", {})
        )
        self.action.set_enabled(False)
        self.action.connect("change-state", lambda *_: None)
        app.add_action(self.action)

    def invalidate(self):
        self.action.set_state(self.variant("a{st}", {}))

    def update(self, frame, line, feed, recorder=None):
        data = self.counters.observe(frame, line, feed, recorder)
        self.action.set_state(self.variant("a{st}", data))
