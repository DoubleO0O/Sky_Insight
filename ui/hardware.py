"""Read-only sensor backend. Run out-of-process so slow drivers cannot block GTK."""

import errno
import json
import math
import os
import re
import sys
import time
from pathlib import Path

VENDORS = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
MODES = ("eco", "balanced", "full", "off")
PCI = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
RUNTIME = {
    "active": "活动",
    "suspended": "休眠",
    "suspending": "正在休眠",
    "resuming": "正在唤醒",
    "unsupported": "电源状态不支持",
}


def text(path):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(16384).strip()
    except (OSError, ValueError):
        return None


def number(path, divisor=1):
    value = text(path)
    try:
        result = int(value) / divisor
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def sensor_value(path, divisor=1, minimum=None, maximum=None):
    """An absent optional flag is different from a flag we could not read."""
    channel = path.name.rsplit("_", 1)[0]
    try:
        for suffix, invalid, reason in (("_enable", "0", "已停用"), ("_fault", "1", "传感器故障")):
            try:
                with path.with_name(channel + suffix).open("r", encoding="ascii") as flag:
                    state = flag.read(64).strip()
            except FileNotFoundError:
                continue
            if state not in ("0", "1"):
                return None, "传感器状态未知"
            if state == invalid:
                return None, reason
        with path.open("r", encoding="ascii") as source:
            raw = source.read(64).strip()
        if not re.fullmatch(r"[+-]?[0-9]{1,20}", raw):
            return None, "读数格式无效"
        value = int(raw) / divisor
    except PermissionError:
        return None, "读取权限不足"
    except FileNotFoundError:
        return None, "读数已消失"
    except OSError as exc:
        return None, "暂无读数" if exc.errno == errno.ENODATA else "读取失败"
    except UnicodeError:
        return None, "读数格式无效"
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        return None, "读数超出范围"
    return value, None


def temperature(directory):
    for path in sorted(directory.glob("hwmon/hwmon*/temp1_input")):
        value, _ = sensor_value(path, 1000, -273.15, 250)
        if value is not None:
            return value
    return None


def intel_clocks(card, device):
    # Both i915 and Xe expose the driver's request separately from the
    # resolved hardware frequency. Keep the two readings on one GT.
    for actual, requested in (
        (card / "gt/gt0/rps_act_freq_mhz", card / "gt/gt0/rps_cur_freq_mhz"),
        (device / "tile0/gt0/freq0/act_freq", device / "tile0/gt0/freq0/cur_freq"),
        (card / "gt_act_freq_mhz", card / "gt_cur_freq_mhz"),
    ):
        values = tuple(number(path) for path in (actual, requested))
        if any(value is not None for value in values):
            return tuple(value if value is not None and value >= 0 else None for value in values)
    return None, None


def vendor_query(address, budget):
    """Only called after full monitoring is explicitly selected."""
    if not Path("/usr/bin/nvidia-smi").is_file():
        return {"note": "未安装 NVIDIA 计量工具"}
    if budget <= 0:
        return {"note": "本轮显卡计量时间已用完"}
    if __name__ == "__main__" and str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    import nvidia

    return nvidia.read(address, budget)


def gpu_paths(root):
    """Also find PCI display devices that have no DRM card (e.g. a sleeping dGPU)."""
    seen = set()
    for card in sorted((root / "class/drm").glob("card[0-9]*")):
        if not re.fullmatch(r"card[0-9]+", card.name):
            continue
        device = card / "device"
        address = os.path.basename(os.path.realpath(device))
        if PCI.fullmatch(address):
            if address in seen:
                continue
            seen.add(address)
        yield card, device, address
    for device in sorted((root / "bus/pci/devices").glob("*")):
        if device.name in seen or not PCI.fullmatch(device.name):
            continue
        # PCI identity attributes are supplied by the kernel, no vendor library.
        if (text(device / "class") or "").startswith("0x03"):
            yield None, device, device.name


def gpus(root, mode):
    if mode == "off":
        return []
    devices = []
    deadline = time.monotonic() + 1.8
    for card, device, address in gpu_paths(root):
        state = text(device / "power/runtime_status")
        label = RUNTIME.get(state, "未知")
        vendor = VENDORS.get(text(device / "vendor"), "图形设备")
        entry = {
            "card": card.name if card else "PCI",
            "vendor": vendor,
            "state": label,
            "pci": address if PCI.fullmatch(address) else None,
        }
        devices.append(entry)
        if mode == "eco" or (mode != "full" and state != "active"):
            continue
        if vendor == "NVIDIA":
            if mode == "full":
                entry.update(vendor_query(address, deadline - time.monotonic()))
                final = RUNTIME.get(text(device / "power/runtime_status"), "未知")
                if final != label:
                    entry["state"] = f"{label} → {final}"
            else:
                entry["note"] = "完整监控才会加载厂商接口"
            continue
        if card is None:
            entry["note"] = "设备未提供 DRM 计数入口"
            continue
        if vendor not in ("AMD", "Intel"):
            entry["note"] = "驱动未提供已知的计数器"
            continue
        if vendor == "AMD":
            # Memory manager counters do not query the SMU sensor interface.
            entry.update(
                dedicated_used=number(device / "mem_info_vram_used"),
                dedicated_total=number(device / "mem_info_vram_total"),
                shared_used=number(device / "mem_info_gtt_used"),
                shared_total=number(device / "mem_info_gtt_total"),
            )
        if mode != "full" and (vendor == "Intel" or text(device / "power/control") != "on"):
            # A previously active device can suspend between reads. Xe clock
            # attributes take a runtime PM reference and AMD sensor reads can
            # restart the autosuspend delay. Only full mode opts in to this.
            entry["note"] = "为避免影响节能，可能唤醒设备或延后休眠的读数仅在完整监控中采集"
            continue
        busy = number(device / "gpu_busy_percent")
        entry.update(
            busy=busy if busy is not None and 0 <= busy <= 100 else None,
            temperature=temperature(device),
            frequency=None,
        )
        if vendor == "Intel":
            entry["frequency"], entry["requested_frequency"] = intel_clocks(card, device)
        for path in sorted(device.glob("hwmon/hwmon*")):
            if entry.get("watts") is None:
                for field in ("power1_average", "power1_input"):
                    watts, _ = sensor_value(path / field, 1_000_000)
                    if watts is not None:
                        entry["watts"] = watts
                        entry["power_kind"] = "平均" if field.endswith("_average") else "瞬时"
                        break
            if vendor == "AMD" and entry["frequency"] is None:
                entry["frequency"], _ = sensor_value(path / "freq1_input", 1_000_000, 0)
    return devices


def power(root):
    values = []
    for node in sorted((root / "class/power_supply").glob("*")):
        kind = text(node / "type")
        entry = {"name": node.name, "type": kind, "online": number(node / "online")}
        if kind == "Battery":
            if number(node / "present") == 0:
                values.append(dict(entry, present=False))
                continue
            health = None
            for prefix in ("energy", "charge"):
                full, design = number(node / (prefix + "_full")), number(node / (prefix + "_full_design"))
                if full is not None and full >= 0 and design and design > 0:
                    health = 100 * full / design
                    break
            watts = number(node / "power_now", 1_000_000)
            if watts is None:
                current, voltage = (
                    number(node / "current_now", 1_000_000),
                    number(node / "voltage_now", 1_000_000),
                )
                if current is not None and voltage is not None:
                    watts = current * voltage
            capacity = number(node / "capacity")
            if capacity is not None and not 0 <= capacity <= 100:
                capacity = None
            entry.update(capacity=capacity, status=text(node / "status"), health=health, watts=watts)
        values.append(entry)
    return values


def system_sensor_source(node, mode):
    """Resolve one non-graphics hwmon source without exposing its physical path."""
    try:
        physical = node.resolve(strict=True)
        link = physical / "device"
        try:
            link.lstat()
        except FileNotFoundError:
            # Virtual and platform sensors may have no device link at all.
            parent = None
        else:
            parent = link.resolve(strict=True)
    except (OSError, RuntimeError):
        # A dangling or unreadable link does not establish a safe parent.
        return None

    # Looking only at the immediate parent misses auxiliary sensors with
    # independent driver names. PCI class is kernel metadata, not telemetry.
    if "drm" in physical.parts or (parent is not None and "drm" in parent.parts):
        return None
    devices = {path for path in physical.parents if PCI.fullmatch(path.name)}
    if parent is not None:
        devices.update(path for path in parent.parents if PCI.fullmatch(path.name))
        devices.add(parent)
    for device in devices:
        kind = text(device / "class") or ""
        if kind.startswith("0x03"):
            return None
        if PCI.fullmatch(device.name) and not re.fullmatch(r"0x[0-9a-f]{6}", kind):
            return None
        if mode != "full" and text(device / "power/runtime_status") in (
            "suspended",
            "suspending",
            "resuming",
        ):
            return None
    # Only the kernel controller number is useful here. A platform or USB
    # parent name may contain device-specific information.
    controller = parent.name if parent and re.fullmatch(r"nvme[0-9]+", parent.name) else None
    return physical, controller


def sensors(root, mode):
    values = []
    for entry in sorted((root / "class/hwmon").glob("hwmon*")):
        if not re.fullmatch(r"hwmon[0-9]+", entry.name):
            continue
        source = system_sensor_source(entry, mode)
        if source is None:
            continue
        node, controller = source
        driver = text(node / "name") or entry.name
        if driver.lower() in ("amdgpu", "radeon", "nouveau", "nvidia", "i915", "xe"):
            continue
        for key, attribute, unit, divisor, low, high in (
            ("temp", "input", "°C", 1000, -273.15, 250),
            ("fan", "input", "RPM", 1, 0, None),
            ("power", "input", "W", 1_000_000, None, None),
            ("power", "average", "W", 1_000_000, None, None),
        ):
            for file in sorted(node.glob(f"{key}[0-9]*_{attribute}")):
                prefix = file.name.rsplit("_", 1)[0]
                if not re.fullmatch(key + r"[0-9]+", prefix):
                    continue
                result, reason = sensor_value(file, divisor, low, high)
                row = {
                    "chip": driver,
                    "hwmon": entry.name,
                    "name": text(node / (prefix + "_label")) or prefix,
                    "source": file.name,
                    "unit": unit,
                    "value": result,
                    "reason": reason,
                }
                if controller and driver == "nvme":
                    row["controller"] = controller
                if attribute == "average" and result is not None:
                    interval = number(node / (prefix + "_average_interval"))
                    if interval and interval > 0:
                        row["interval_ms"] = interval
                values.append(row)
    return values


def mount_name(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def btrfs_members(root):
    # A Btrfs subvolume can have a synthetic st_dev. Its mount source names
    # just one member, while sysfs links every visible block device.
    index = {}
    try:
        for directory in (root / "fs/btrfs").glob("*/devices"):
            members = {}
            for node in directory.iterdir():
                dev = text(node / "dev")
                if not dev or not re.fullmatch(r"[0-9]+:[0-9]+", dev) or len(members) >= 256:
                    members.clear()
                    break
                members[node.name] = dev
            for name in members:
                index[name] = members if name not in index else None
    except OSError:
        return {}
    return index


def mount_points(root=Path("/sys")):
    result = []
    btrfs = None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as info:
            for line in info:
                head, sep, tail = line.partition(" - ")
                fields, fstype = head.split(), tail.split()
                if (
                    not sep
                    or len(fields) < 5
                    or not fstype
                    or fstype[0]
                    not in ("ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs3", "zfs")
                ):
                    continue
                where = mount_name(fields[4])
                item = {"device": fields[2], "mount": where, "type": fstype[0]}
                if fstype[0] == "btrfs" and len(fstype) > 1:
                    if btrfs is None:
                        btrfs = btrfs_members(root)
                    source = mount_name(fstype[1])
                    if source.startswith("/dev/") and (members := btrfs.get(source[5:])):
                        item["members"] = members
                try:
                    st = os.statvfs(where)
                    item.update(capacity=st.f_frsize * st.f_blocks, available=st.f_frsize * st.f_bavail)
                except OSError:
                    item["error"] = "容量不可读"
                result.append(item)
                if len(result) >= 256:
                    break
    except OSError:
        pass
    return result


def frequencies(root):
    result = {}
    for path in (root / "devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
        result[path.parent.parent.name] = number(path, 1000)
    # A machine can expose cpufreq policies for only some online cores.
    try:
        with open("/proc/cpuinfo", encoding="ascii", errors="replace") as info:
            key = None
            for line in info:
                tag, _, value = line.partition(":")
                if tag.strip() == "processor":
                    key = "cpu" + value.strip() if value.strip().isdigit() else None
                elif tag.strip() == "cpu MHz" and key and result.get(key) is None:
                    try:
                        mhz = float(value.strip())
                        if math.isfinite(mhz) and mhz >= 0:
                            result[key] = mhz
                    except ValueError:
                        continue
    except OSError:
        pass
    return result


def drm_record(content):
    """Parse only kernel-provided driver counters, never command lines or paths."""
    fields = dict(line.split(":", 1) for line in content.splitlines() if ":" in line)
    client = fields.get("drm-client-id", "").strip()
    device = fields.get("drm-pdev", "").strip()
    if not client.isdecimal() or not PCI.fullmatch(device):
        return None
    row = {
        "device": device,
        "client": int(client),
        "engines": {},
        "memory": {},
        "capacity": {},
        "cycles": {},
        "total_cycles": {},
        "max_hz": {},
        "shared": {},
        "allocated": {},
    }
    units = {"B": 1, "KiB": 1024, "MiB": 1048576}
    frequency = {"Hz": 1, "kHz": 1000, "KHz": 1000, "MHz": 1000000}
    for field, data in fields.items():
        parts = data.split()
        if not parts or len(parts) > 2 or not parts[0].isdecimal():
            continue
        value = int(parts[0])
        unit = parts[1] if len(parts) == 2 else "B"
        if field.startswith("drm-engine-capacity-"):
            if len(parts) == 1 and value:
                row["capacity"][field.removeprefix("drm-engine-capacity-")] = value
        elif field.startswith("drm-engine-") and unit == "ns":
            row["engines"][field.removeprefix("drm-engine-")] = value
        elif field.startswith("drm-total-cycles-"):
            if len(parts) == 1:
                row["total_cycles"][field.removeprefix("drm-total-cycles-")] = value
        elif field.startswith("drm-cycles-") and len(parts) == 1:
            row["cycles"][field.removeprefix("drm-cycles-")] = value
        elif field.startswith("drm-maxfreq-") and unit in frequency and value > 0:
            row["max_hz"][field.removeprefix("drm-maxfreq-")] = value * frequency[unit]
        elif field.startswith("drm-total-") and unit in units:
            row["allocated"][field.removeprefix("drm-total-")] = value * units[unit]
        elif field.startswith("drm-shared-") and unit in units:
            row["shared"][field.removeprefix("drm-shared-")] = value * units[unit]
        elif field.startswith("drm-resident-") and unit in units:
            row["memory"][field.removeprefix("drm-resident-")] = value * units[unit]
        elif field.startswith("drm-memory-") and unit in units:
            row["memory"].setdefault(field.removeprefix("drm-memory-"), value * units[unit])
    return row


def clients():
    entries = {}
    count = 0
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            stat = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
            start = int(stat[19])
            for fd in (proc / "fd").iterdir():
                count += 1
                if count > 16384:
                    return list(entries.values()), True
                try:
                    if not os.readlink(fd).startswith("/dev/dri/"):
                        continue
                    data = drm_record(text(proc / "fdinfo" / fd.name) or "")
                    if not data:
                        continue
                    check = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                    if int(check[19]) != start:
                        break
                    row = entries.setdefault((data["device"], data["client"]), {**data, "owners": []})
                    identity = (int(proc.name), start)
                    if identity not in row["owners"]:
                        row["owners"].append(identity)
                except (OSError, IndexError, ValueError):
                    continue
        except (OSError, IndexError, ValueError):
            continue
    return list(entries.values()), False


def sample(mode):
    if mode not in MODES:
        raise ValueError("unknown monitoring mode")
    root = Path("/sys")
    cards = gpus(root, mode)
    values = [card["busy"] for card in cards if card.get("busy") is not None]
    if mode == "off":
        state = "GPU 监控已关闭"
    elif cards:
        state = "  ·  ".join(c["vendor"] + " " + c["state"] for c in cards[:2])
    else:
        state = "未检测到可见显卡"
    drm, truncated = clients() if mode == "full" and cards else ([], False)
    return {
        "mode": mode,
        "time": time.clock_gettime(time.CLOCK_BOOTTIME),
        "monotonic": time.monotonic(),
        "wall_ms": int(time.time() * 1000),
        "cards": cards,
        "gpu_busy": max(values, default=None),
        "gpu_state": state,
        "clients": drm,
        "truncated": truncated,
        "power": power(root),
        "sensors": sensors(root, mode),
        "mounts": mount_points(),
        "frequencies": frequencies(root),
    }


if __name__ == "__main__":
    print(json.dumps(sample(sys.argv[1]), allow_nan=False))
