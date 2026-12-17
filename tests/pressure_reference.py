"""Bracket live, read-only Linux PSI and swap measurements with an independent observer.

Run as a normal user. The output contains only the named system counters, timing
data and hashes. No process lists, endpoints, device names or boot IDs are saved.
"""

import argparse
import hashlib
import json
import math
import os
import signal
import subprocess
import time
from itertools import pairwise
from pathlib import Path

RESOURCES = ("cpu", "memory", "io")
DIRECTIONS = ("in", "out")
CALIBRATION = 8
SAMPLES = 30
MAX_BRACKET_MS = 100
REFERENCE_FIELDS = {
    "uptime",
    "load_1",
    "load_5",
    "load_15",
    "swap_in_pages",
    "swap_out_pages",
    *(
        f"{name}.{kind}_{key}"
        for name in RESOURCES
        for kind in ("some", "full")
        for key in ("us", "avg10")
    ),
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def percentile(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def reference():
    begin = time.monotonic_ns()
    counters = {}
    for name in RESOURCES:
        lines = (Path("/proc/pressure") / name).read_text(encoding="ascii").splitlines()
        for line in lines:
            kind, *fields = line.split()
            items = dict(item.split("=") for item in fields)
            counters[f"{name}.{kind}_us"] = int(items["total"])
            counters[f"{name}.{kind}_avg10"] = float(items["avg10"])
    pages = Path("/proc/vmstat").read_text(encoding="ascii").splitlines()
    swap = {row.split()[0]: int(row.split()[1]) for row in pages if row.startswith("pswp")}
    for direction in DIRECTIONS:
        counters[f"swap_{direction}_pages"] = swap["pswp" + direction]
    load = Path("/proc/loadavg").read_text(encoding="ascii").split()
    for key, value in zip(("load_1", "load_5", "load_15"), load[:3], strict=True):
        counters[key] = float(value)
    counters["uptime"] = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
    return {"begin_ns": begin, "counters": counters, "end_ns": time.monotonic_ns()}


def observed(frame):
    require(frame.get("schema") == 1 and not frame["dropped"], "expected a complete sampler stream")
    require(frame.get("suspended_ms") is None, "suspension invalidated this comparison")
    system = frame["system"]
    result = {}
    for name in RESOURCES:
        for key in ("some_us", "full_us", "some_avg10", "full_avg10", "stalled"):
            result[f"{name}.{key}"] = system["pressure"][name][key]
    for direction in DIRECTIONS:
        for suffix in ("pages", "bps"):
            key = f"swap_{direction}_{suffix}"
            result[key] = system[key]
    for key, value in zip(("load_1", "load_5", "load_15"), system["load"], strict=True):
        result[key] = value
    result["uptime"] = system["uptime"]
    return {
        "sequence": frame["sequence"],
        "wall_ms": frame["wall_ms"],
        "window_ms": frame["window_ms"],
        "scan_us": frame["scan_us"],
        "counters": result,
    }


def read_pair(engine):
    before = reference()
    engine.stdin.write(b"sample\n")
    engine.stdin.flush()
    frame = json.loads(engine.stdout.readline())
    after = reference()
    return {"before": before, "reported": observed(frame), "after": after}


def bracket_ms(row):
    before, after = row["before"], row["after"]
    stamps = (before["begin_ns"], before["end_ns"], after["begin_ns"], after["end_ns"])
    require(all(type(n) is int and n >= 0 for n in stamps), "invalid clock readings")
    require(stamps[0] < stamps[1] <= stamps[2] < stamps[3], "invalid clock order")
    return (stamps[-1] - stamps[0]) / 1e6


def clock_bounds(previous, current):
    old, now = previous["reported"], current["reported"]
    require(now["sequence"] == old["sequence"] + 1, "nonconsecutive observations")
    # Both sample starts are between the two independent reads. The engine
    # reports its actual monotonic duration as a whole number of milliseconds.
    require(previous["after"]["end_ns"] <= current["before"]["begin_ns"], "clock overlap")
    shortest = (current["before"]["end_ns"] - previous["after"]["begin_ns"]) / 1e9
    longest = (current["after"]["begin_ns"] - previous["before"]["end_ns"]) / 1e9
    require(type(now["window_ms"]) is int and now["window_ms"] > 0, "invalid clock interval")
    seconds = now["window_ms"] / 1000
    end = seconds + 0.001
    require(0 < shortest <= longest and shortest <= end and seconds <= longest, "clock mismatch")
    return shortest, longest, seconds, end


def calibrate(rows, page_size):
    require(len(rows) == CALIBRATION + 1, "missing calibration endpoint")
    require(type(page_size) is int and page_size > 0, "invalid page size")
    width = percentile([bracket_ms(r) for r in rows])
    for previous, current in pairwise(rows):
        clock_bounds(previous, current)
    require(0 < width <= MAX_BRACKET_MS, "calibration reads too far apart")
    return {
        "calibration_windows": CALIBRATION,
        "test_windows": SAMPLES,
        "page_bytes": page_size,
        "calibration_p95_ms": width,
        "max_bracket_ms": min(MAX_BRACKET_MS, max(20, math.ceil(width * 3))),
        "window_resolution_ms": 1,
        "psi_resolution_us": 1,
        "near_zero": {"percent_points": 0.1, "bytes_per_second": page_size},
    }


def compare(previous, current, limits):
    old, now = previous["reported"], current["reported"]
    require(bracket_ms(previous) > 0 and bracket_ms(current) > 0, "invalid bracket")
    shortest, longest, seconds, end = clock_bounds(previous, current)
    pre, post = current["before"]["counters"], current["after"]["counters"]
    earlier, later = previous["before"]["counters"], previous["after"]["counters"]
    require(
        all(row.keys() == REFERENCE_FIELDS for row in (pre, post, earlier, later)),
        "incomplete reference fields",
    )
    result = {}

    def check(key, low, high, near_zero, formula=True):
        actual = now["counters"][key]
        require(type(actual) in (int, float) and math.isfinite(actual), "missing " + key)
        expected = (low + high) / 2
        error = abs(expected - actual)
        result[key] = {
            "reference": expected,
            "reported": actual,
            "absolute": error,
            "relative": error / abs(expected) if abs(expected) > near_zero else None,
            "minimum": low,
            "maximum": high,
            "passed": formula and low - 1e-8 <= actual <= high + 1e-8,
        }

    for key, first in pre.items():
        last = post[key]
        if key.endswith(("_us", "_pages")) or key == "uptime":
            require(earlier[key] <= later[key] <= first <= last, "counter reset " + key)
            baseline = old["counters"][key]
            require(
                type(baseline) in (int, float) and earlier[key] <= baseline <= later[key],
                "unverified baseline " + key,
            )
        check(key, min(first, last), max(first, last), 0.1 if key.endswith("_avg10") else 1)

    def rate(key, source, factor, near_zero):
        low = (pre[source] - later[source]) * factor / longest
        high = (post[source] - earlier[source]) * factor / shortest
        # Independently reject wrong units or a nominal one-second denominator,
        # even if the observer straddled an increment and its envelope is broad.
        delta = (now["counters"][source] - old["counters"][source]) * factor
        actual = now["counters"][key]
        require(type(actual) in (int, float), "missing " + key)
        correct = delta / end - 1e-8 <= actual <= delta / seconds + 1e-8
        check(key, low, high, near_zero, correct)

    for name in RESOURCES:
        rate(f"{name}.stalled", f"{name}.some_us", 1 / 10000, limits["near_zero"]["percent_points"])
    for direction in DIRECTIONS:
        rate(
            f"swap_{direction}_bps",
            f"swap_{direction}_pages",
            limits["page_bytes"],
            limits["near_zero"]["bytes_per_second"],
        )
    require(result.keys() == now["counters"].keys(), "unverified fields")
    return result


def summarize(rows, limits):
    require(len(rows) == 1 + CALIBRATION + SAMPLES, "incomplete run")
    require(limits == calibrate(rows[: CALIBRATION + 1], limits["page_bytes"]), "changed limits")
    measured = rows[CALIBRATION:]
    diffs = [compare(a, b, limits) for a, b in pairwise(measured)]
    widths = [bracket_ms(row) for row in measured]
    timing_ok = percentile(widths) <= limits["max_bracket_ms"] and max(widths) <= MAX_BRACKET_MS
    summary = {}
    for key in diffs[0]:
        entries = [row[key] for row in diffs]
        relative = [entry["relative"] for entry in entries if entry["relative"] is not None]
        summary[key] = {
            "samples": len(entries),
            "abs_p95": percentile([entry["absolute"] for entry in entries]),
            "rel_p95": percentile(relative),
            "relative_samples": len(relative),
            "peak_abs": max(entry["absolute"] for entry in entries),
            "nonzero": sum(entry["reported"] != 0 for entry in entries),
            "passed": timing_ok and all(entry["passed"] for entry in entries),
        }
    return diffs, summary


def save(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2, allow_nan=False)
        output.write("\n")


def fingerprint(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def timeout(*_):
    raise TimeoutError("sampler did not return in time")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path, help="a new directory for the comparison")
    cli.add_argument("--installed", action="store_true", help="run the installed engine")
    opts = cli.parse_args()
    require(os.geteuid() != 0, "run this check as a normal user")
    target = Path(os.environ.get("CARGO_TARGET_DIR", "target"))
    base = Path("/usr/lib/sky-insight") if opts.installed else target / "release"
    binary = base / "sky-insight-engine"
    binary = binary.resolve(strict=True)
    folder = opts.output
    folder.mkdir(mode=0o700)
    page_bytes = os.sysconf("SC_PAGE_SIZE")
    info = {
        "kernel": os.uname().release,
        "installed": opts.installed,
        "engine_sha256": fingerprint(binary),
        "observer_sha256": fingerprint(Path(__file__)),
        "page_bytes": page_bytes,
    }
    save(folder / "environment.json", info)
    rows = []
    signal.signal(signal.SIGALRM, timeout)
    engine = subprocess.Popen([binary, "--stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        signal.alarm(70)
        engine.stdin.write(b"interval 60000\n")
        engine.stdin.flush()
        initial = observed(json.loads(engine.stdout.readline()))
        require(initial["window_ms"] is None, "expected fresh engine")
        for key, value in initial["counters"].items():
            if key.endswith(("stalled", "_bps")):
                require(value is None, "invented first-window rate")
        with (folder / "raw.jsonl").open("x", encoding="utf-8") as raw:
            started = time.monotonic()
            for i in range(CALIBRATION + SAMPLES + 1):
                if i:
                    time.sleep(max(0, 1 - (time.monotonic() - started)))
                started = time.monotonic()
                pair = read_pair(engine)
                rows.append(pair)
                print(json.dumps(pair, allow_nan=False), file=raw, flush=True)
                if i == CALIBRATION:
                    limits = calibrate(rows, page_bytes)
                    save(folder / "limits.json", limits)
    finally:
        signal.alarm(0)
        engine.stdin.close()
        try:
            engine.wait(timeout=3)
        except subprocess.TimeoutExpired:
            engine.kill()
            engine.wait(timeout=3)
        engine.stdout.close()
    require(engine.returncode == 0, "sampler failed to shut down")
    require(info["engine_sha256"] == fingerprint(binary), "binary changed")
    diffs, summary = summarize(rows, limits)
    save(folder / "diffs.json", diffs)
    save(folder / "results.json", summary)
    failed = [key for key, result in summary.items() if not result["passed"]]
    require(not failed, "outside measurement bounds: " + ", ".join(failed))
    print(f"PASS {len(summary)} pressure, swap, load and uptime fields across {SAMPLES} windows")


if __name__ == "__main__":
    main()
