"""Optional read-only NVIDIA counters. Loaded only by an opted-in hardware worker."""

import csv
import math
import os
import re
import subprocess
import time
from pathlib import Path

SMI = "/usr/bin/nvidia-smi"
FORMAT = "--format=csv,noheader,nounits"
FAILURES = (subprocess.SubprocessError, OSError, ValueError, StopIteration, csv.Error)
ENGINES = {"sm": "计算", "mem": "显存活动", "enc": "编码", "dec": "解码", "jpg": "JPEG", "ofa": "光流"}


def canonical(value):
    label = value.strip().lower()
    match = re.fullmatch(r"(?:0000)?([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])", label)
    return match[1] if match else None


def run(args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return subprocess.run(
        [SMI, *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        timeout=min(remaining, 1.2),
        encoding="utf-8",
        errors="replace",
        env={"LC_ALL": "C", "PATH": "/usr/bin"},
    ).stdout


def owners():
    """Only return PID and start ticks for visible instances of this user."""
    own = {}
    with os.scandir("/proc") as entries:
        for index, entry in enumerate(entries):
            if index >= 8192:
                break
            if not entry.name.isdecimal():
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                fields = (Path(entry.path) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                if fields[0] not in (b"X", b"x", b"Z"):
                    own[int(entry.name)] = int(fields[19])
            except (OSError, IndexError, ValueError):
                continue
    return own


def process_rows(output, index, before, after):
    """Map pmon's named columns. Discard its command column and ambiguous rows."""
    columns, units, result = [], [], {}
    duplicates = set()
    for line in output.splitlines()[:4096]:
        parts = line.lstrip("# ").split()
        if not parts:
            continue
        if line.lstrip().startswith("#"):
            if parts[:3] == ["gpu", "pid", "type"]:
                columns, units = parts, []
            elif columns and parts[0].casefold() == "idx":
                units = parts
            continue
        if not columns or len(parts) < 3 or parts[0] != str(index) or not parts[1].isdecimal():
            continue
        pid = int(parts[1])
        if pid not in before or after.get(pid) != before[pid]:
            continue
        if pid in result:
            duplicates.add(pid)
            continue
        engines = {}
        row = {"pid": pid, "start": before[pid], "engines": engines}
        for pos, name in enumerate(columns):
            if name == "command":
                break
            if pos >= len(parts) or not parts[pos].isdecimal():
                continue
            value = int(parts[pos])
            if name in ENGINES and 0 <= value <= 100:
                engines[name] = value
            if name == "fb" and pos < len(units) and units[pos] in ("MB", "MiB"):
                row["framebuffer"] = f"{value} {units[pos]}"
        result[pid] = row
    return [row for pid, row in result.items() if pid not in duplicates][:256]


def read(address, budget):
    if not address or canonical(address) != address:
        return {"error": "无法核对显卡的 PCI 地址"}
    deadline = time.monotonic() + budget
    fields = "index,pci.bus_id,utilization.gpu,memory.used,memory.total,clocks.current.graphics,temperature.gpu,power.draw"
    try:
        data = run(["-i", address, "--query-gpu=" + fields, FORMAT], deadline)
        values = [value.strip() for value in next(csv.reader(data.splitlines()))]
        if len(values) != 8 or not values[0].isdecimal() or canonical(values[1]) != address:
            return {"error": "厂商接口返回的显卡身份不一致"}
    except FAILURES:
        return {"error": "厂商接口返回失败或超时"}
    row = {}
    keys = ("busy", "dedicated_used", "dedicated_total", "frequency", "temperature", "watts")
    for key, value in zip(keys, values[2:], strict=True):
        try:
            amount = float(value)
        except ValueError:
            continue
        if not math.isfinite(amount) or (key != "temperature" and amount < 0):
            continue
        if key == "busy" and amount > 100:
            continue
        row[key] = amount * 1024**2 if key.startswith("dedicated_") else amount

    # pmon uses a numeric GPU index. Check it against the PCI ID again before
    # returning any PID data. A failed optional query must not erase card data.
    index = values[0]
    try:
        before = owners()
        result = run(["pmon", "-i", index, "-s", "um", "-c", "1"], deadline)
        after = owners()
        observed = run(["-i", index, "--query-gpu=pci.bus_id", FORMAT], deadline)
        if canonical(observed) != address:
            row["process_note"] = "显卡编号发生变化，本次不显示进程"
        else:
            row["processes"] = process_rows(result, int(index), before, after)
            if not row["processes"]:
                row["process_note"] = "未取得当前用户的可核对进程计数"
    except FAILURES:
        row["process_note"] = "进程计量不可用或查询超时"
    return row
