"""Human-readable metrics derived from the current system and hardware samples."""

from model import cpu_caption, cpu_warning, disk_problem, percent, size, stamp

LAYERS = {"device": "整盘", "partition": "分区", "mapped": "映射", "virtual": "虚拟", "unknown": "未知"}
DISK_GAPS = {
    "unknown_identity": "无法核实设备身份，暂停计算速率",
    "baseline": "等待同一设备的下一次采样",
    "changed": "设备或分区已变化，正在重新采样",
    "counter_reset": "计数回退，跳过本次区间",
}
POWER_STATES = {"Charging": "充电", "Discharging": "放电", "Not charging": "未充电", "Full": "已充满"}
NETWORK_GAPS = {
    "unknown_identity": "无法确认接口身份，暂停计算速率",
    "baseline": "等待同一接口的下一次采样",
    "changed": "接口已变化，正在重新采样",
    "rx_reset": "接收计数回退，本次接收速率缺测",
    "tx_reset": "发送计数回退，本次发送速率缺测",
    "counter_reset": "收发计数回退，跳过本次区间",
}


def quantity(value, unit, decimals=1):
    return "—" if value is None else f"{value:.{decimals}f} {unit}"


def speed(value, binary=True, bits=False):
    if value is None:
        return "—"
    if bits:
        return size(value * 8, False).replace("B", "bit") + "/s"
    return size(value, binary) + "/s"


def processor(frame, binary):
    system = frame.get("system") or {}
    load = system.get("load")
    mem = frame.get("memory") or {}
    cpu = frame.get("cpu") or {}
    total = cpu.get("elapsed_ticks")
    expected = cpu.get("expected_ticks")
    timing = "—"
    note = cpu_caption(frame) if cpu.get("busy") is None else "实际 / 预计，单位为 ticks"
    if total is not None and expected is not None:
        timing = f"{total} / {expected:.1f}"
        if cpu.get("busy") is None:
            note = cpu_warning(total, expected)

    def memory(key):
        return size(mem.get(key), binary)

    yield (
        "处理器",
        [
            ("整机忙碌", percent(cpu.get("busy")), "不计空闲和 I/O 等待时间"),
            ("CPU 计时", timing, note),
            ("平均负载", "  /  ".join(f"{v:.2f}" for v in load) if load else "—", "过去 1、5、15 分钟"),
            ("I/O 等待", percent(cpu.get("iowait")), "内核估计值，计数回退时跳过本次读数"),
        ],
    )
    yield (
        "内存与交换",
        [
            ("已用 / 总量", f"{memory('used')}  /  {memory('total')}", "已用 = 总量 − 可用量"),
            ("可用", memory("available"), "内核估计可供新应用使用的内存"),
            ("缓存", memory("cache"), "可回收部分可能已计入可用量"),
            ("交换分区", f"{memory('swap_used')}  /  {memory('swap_total')}", "已用 / 总量"),
            (
                "换入 / 换出",
                f"{speed(system.get('swap_in_bps'), binary)}  /  {speed(system.get('swap_out_bps'), binary)}",
                "内核换页计数的区间差值",
            ),
        ],
    )


def graphics(hw, binary, processes):
    by_owner = {(p["pid"], p["start"]): p["name"] for p in processes}
    for dev in hw.get("cards", ()):
        name = "   ·   ".join(str(s) for s in (dev["vendor"], dev["card"], dev.get("pci")) if s)

        def memory_pair(region, dev=dev):
            return " / ".join(size(dev.get(f"{region}_{key}"), binary) for key in ("used", "total"))

        rows = [
            ("电源状态", dev["state"], dev.get("error") or dev.get("note") or "来自内核运行时电源管理"),
            ("GPU 忙碌", percent(dev.get("busy")), "驱动提供的设备利用率"),
            ("专用显存", memory_pair("dedicated"), "已用 / 总量"),
            ("共享区域", memory_pair("shared"), "GTT 已用 / 总量，不代表独占物理内存"),
            ("实际频率", quantity(dev.get("frequency"), "MHz", 0), "驱动报告的图形时钟"),
            ("温度", quantity(dev.get("temperature"), "°C"), "驱动温度传感器"),
            ("功率", quantity(dev.get("watts"), "W"), dev.get("power_kind", "厂商") + "读数"),
        ]
        if "requested_frequency" in dev:
            rows.append(
                (
                    "请求频率",
                    quantity(dev["requested_frequency"], "MHz", 0),
                    "驱动请求值，硬件实际运行频率可能不同",
                )
            )
        if dev.get("process_note"):
            rows.append(("厂商进程统计", "—", dev["process_note"]))
        yield name, rows
        if dev.get("processes"):
            from nvidia import ENGINES

            counters = []
            for record in dev["processes"]:
                key = record["pid"], record["start"]
                owner = by_owner.get(key, "已退出或不可见")
                loads = [
                    f"{ENGINES[field]} {value}%"
                    for field, value in record["engines"].items()
                    if field in ENGINES
                ]
                counters.append(
                    (
                        f"{owner} · {record['pid']}",
                        "    ".join(loads) or "引擎读数不可用",
                        "帧缓冲区 " + record.get("framebuffer", "—"),
                    )
                )
            yield "NVIDIA 进程  ·  厂商采样区间，与 DRM 客户端可能重叠", counters
        clients = []
        for client in hw.get("clients", ()):
            if client["device"] != dev.get("pci"):
                continue
            names = [
                f"{by_owner.get((pid, start), '已退出或不可见')} · {pid}" for pid, start in client["owners"]
            ]
            owner = "、".join(names)
            if len(names) > 1:
                owner = "共享  " + owner
            engines = []
            for key in sorted(client["engines"].keys() | client.get("cycles", {}).keys()):
                capacity = client.get("capacity", {}).get(key, 1)
                basis = {"time": "忙碌时间", "cycles": "设备周期", "maxfreq": "最高频率折算"}.get(
                    client.get("basis", {}).get(key), "缺少有效区间"
                )
                engines.append(f"{key} ×{capacity}  {percent(client.get('usage', {}).get(key))} · {basis}")
            ram = []
            for field, label in (("memory", "驻留"), ("allocated", "申请"), ("shared", "共享")):
                for region, amount in client.get(field, {}).items():
                    ram.append(f"{region} {label} {size(amount, binary)}")
            clients.append(
                (owner, "   ".join(engines) or "引擎计数不可用", "   ".join(ram) or "无显存统计")
            )
        if clients:
            yield "DRM 客户端  ·  单引擎 100%，共享对象只列一次", clients
    if hw.get("truncated"):
        yield "覆盖范围", [("文件描述符", "部分结果", "本次读取达到上限，未扫描所有客户端")]


def storage(system, hw, binary):
    if problem := disk_problem(system):
        reason = {
            "PermissionDenied": "没有读取权限",
            "NotFound": "系统未提供磁盘统计",
            "InvalidData": "磁盘数据不完整",
            "UnknownLayer": "部分设备类型未确认",
        }.get(problem, "读取失败")
        yield "磁盘计数器", [("设备统计", reason, "总览已暂停合计，仍可查看可用设备和挂载点")]
    disks = list(system.get("disks", {}).values())
    names = {f"{d['major']}:{d['minor']}": d["name"] for d in disks}
    for layer, title in LAYERS.items():
        rows = []
        for item in disks:
            if item["layer"] != layer:
                continue
            read = speed(item.get("read_bps"), binary)
            write = speed(item.get("write_bps"), binary)
            iops = quantity(item.get("iops"), "IOPS")
            latency = quantity(item.get("latency_ms"), "ms", 2)
            busy = percent(item.get("busy"))
            title_text = item["name"]
            if item.get("capacity") is not None:
                title_text += f"  ·  {size(item['capacity'], binary)}"
            note = DISK_GAPS.get(item.get("rate_status")) or f"{iops}    平均 {latency}    忙碌 {busy}"
            rows.append((title_text, f"读 {read}    写 {write}", note))
        if rows:
            yield title, rows
    mounts = []
    for m in hw.get("mounts", ()):
        dev = names.get(m["device"], m["device"])
        if m["type"] == "btrfs":
            members = m.get("members")
            if not members:
                dev = "成员设备未确认"
            elif all(names.get(number) == name for name, number in members.items()):
                dev = "可见成员 " + "、".join(sorted(members))
            else:
                dev = "设备已变化，成员待核对"
        mounts.append(
            (
                m["mount"],
                f"{dev}   ·   {m['type']}",
                m.get("error")
                or f"可用 {size(m.get('available'), binary)} / {size(m.get('capacity'), binary)}",
            )
        )
    if mounts:
        yield "本地挂载点  ·  容量受文件系统保留空间影响", mounts


def network(system, binary, bits):
    if problem := system.get("errors", {}).get("/proc/net/dev"):
        reason = {
            "PermissionDenied": "没有读取权限",
            "NotFound": "系统未提供接口统计",
            "InvalidData": "接口数据不完整",
        }.get(problem, "读取失败")
        yield "网络计数器", [("接口统计", reason, "总览已暂停合计，仍可查看有效接口")]
    for physical, title in [(True, "设备接口"), (False, "回环与虚拟接口"), (None, "类型未确认")]:
        rows = []
        for row in system.get("interfaces", {}).values():
            if row.get("physical") is not physical:
                continue
            rx = speed(row.get("rx_bps"), binary, bits)
            tx = speed(row.get("tx_bps"), binary, bits)
            totals = f"累计收 {size(row['rx'], binary)}   发 {size(row['tx'], binary)}"
            note = NETWORK_GAPS.get(row.get("rate_status"))
            rows.append(
                (
                    row["name"],
                    f"收 {rx}    发 {tx}",
                    f"{note}  ·  {totals}" if note else totals,
                )
            )
        if rows:
            yield title, rows


def sensors(hw):
    for d in hw.get("power", ()):
        if d["type"] == "Battery":
            if d.get("present") is False:
                yield d["name"], [("电池", "未安装", "设备报告电池不在位")]
                continue
            yield (
                d["name"],
                [
                    ("电量", percent(d.get("capacity")), POWER_STATES.get(d.get("status"), "未知")),
                    ("健康度", percent(d.get("health")), "实际充满容量 / 设计容量"),
                    ("当前功率", quantity(d.get("watts"), "W", 2), "电池侧读数，正负方向由驱动定义"),
                ],
            )
        else:
            online = {0: "未接入", 1: "已接入"}.get(d["online"], "未知")
            yield "外部供电", [(d["name"], online, d["type"] or "未知类型")]
    rows = []
    for s in hw.get("sensors", ()):
        reading = quantity(s["value"], s["unit"], 0 if s["unit"] == "RPM" else 1)
        source = s.get("source", "")
        note = [s.get("controller") or s["chip"]]
        if s.get("hwmon") and s["hwmon"] != note[0]:
            note.append(s["hwmon"])
        if source:
            note.append(source)
        if source.startswith("power"):
            note.append("平均" if source.endswith("_average") else "瞬时")
            if s.get("interval_ms"):
                note.append(f"{s['interval_ms']:g} ms")
        if s["value"] is None:
            note.append(s.get("reason") or "传感器不可用")
        rows.append((s["name"], reading, " · ".join(note)))
    if rows:
        yield "温度、风扇与功率", rows


def freshness(hw):
    if hw.get("stale"):
        last = "，上次更新于 " + stamp(hw["wall_ms"]) if hw.get("wall_ms") else ""
        return "传感器读数已过期" + last
    if hw.get("error"):
        return hw["error"]
    if hw.get("wall_ms"):
        return "传感器更新于 " + stamp(hw["wall_ms"])
    return "正在读取传感器…"
