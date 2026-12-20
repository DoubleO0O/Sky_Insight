import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import hardware
from devices import graphics, processor, sensors, storage
from history import sensor_context
from model import cpu_caption


class HardwareTests(unittest.TestCase):
    def test_partition_identity_gaps_do_not_look_like_idle_devices(self):
        disk = {"name": "vda1", "major": 253, "minor": 1, "layer": "partition", "capacity": 4_194_304}
        system = {"disks": {"vda1": disk}}
        for state, message in (
            ("unknown_identity", "无法核实"),
            ("baseline", "下一次采样"),
            ("changed", "已变化"),
            ("counter_reset", "计数回退"),
        ):
            disk["rate_status"] = state
            title, rows = next(storage(system, {}, True))
            self.assertEqual(title, "分区")
            self.assertIn("MiB", rows[0][0])
            self.assertEqual(rows[0][1], "读 —    写 —")
            self.assertIn(message, rows[0][2])
        disk.update(rate_status="ok", read_bps=0, write_bps=0, iops=0, busy=0)
        row = next(storage(system, {}, False))[1][0]
        self.assertIn("MB", row[0])
        self.assertIn("0.0 IOPS", row[2])
        self.assertIn("平均 —", row[2])

    def test_cpu_timing_message_distinguishes_baseline_skew_and_idle(self):
        frame = {"cores": {"cpu0": None}, "cpu": None}
        self.assertIn("基线", cpu_caption(frame))
        frame["cpu"] = {"busy": None, "iowait": None, "elapsed_ticks": 67, "expected_ticks": 100.0}
        self.assertIn("计时异常", cpu_caption(frame))
        rows = {name: (value, hint) for name, value, hint in next(processor(frame, True))[1]}
        self.assertEqual(rows["整机忙碌"][0], "—")
        self.assertEqual(rows["CPU 计时"][0], "67 / 100.0")
        frame["cpu"] = {"busy": 0, "iowait": 0, "elapsed_ticks": 100, "expected_ticks": 100.0}
        self.assertIn("0.0%", cpu_caption(frame))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.card = self.root / "class/drm/card0/device"
        self.card.mkdir(parents=True)

    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(text))

    def test_sleeping_nvidia_never_starts_a_vendor_probe_in_default_modes(self):
        self.put(self.card / "vendor", "0x10de")
        self.put(self.card / "power/runtime_status", "suspended")
        with patch.object(hardware, "vendor_query", side_effect=AssertionError("would wake")):
            for mode in ("eco", "balanced"):
                card = hardware.gpus(self.root, mode)[0]
                self.assertEqual(card["state"], "休眠")
                self.assertIsNone(card.get("busy"))

    def test_unknown_runtime_state_defers_telemetry(self):
        self.put(self.card / "vendor", "0x1002")
        self.put(self.card / "gpu_busy_percent", "75")
        self.assertIsNone(hardware.gpus(self.root, "balanced")[0].get("busy"))

    def test_gpu_disabled_does_not_traverse_devices(self):
        with patch("hardware.Path.glob", side_effect=AssertionError("unexpected access")):
            self.assertEqual(hardware.gpus(self.root, "off"), [])

    def attach_chip(self, device):
        """Match both symlinks exposed by the Linux hwmon class."""
        chip = device / "hwmon/hwmon7"
        self.put(chip / "name", "board_sensor")
        self.put(chip / "temp1_input", "51000")
        self.put(chip / "fan1_input", "880")
        (chip / "device").symlink_to(device, target_is_directory=True)
        visible = self.root / "class/hwmon/hwmon7"
        visible.parent.mkdir(parents=True)
        visible.symlink_to(chip, target_is_directory=True)
        return chip

    def test_graphics_board_child_is_not_polled_as_a_motherboard_sensor(self):
        gpu = self.root / "devices/pci0000:00/0000:01:00.0"
        self.put(gpu / "class", "0x030200")
        self.attach_chip(gpu / "i2c-5/5-004c")
        for state in ("active", "resuming", "suspended", "unsupported"):
            self.put(gpu / "power/runtime_status", state)
            for mode in hardware.MODES:
                with (
                    self.subTest(mode=mode, state=state),
                    patch.object(hardware, "sensor_value", side_effect=AssertionError("driver read")),
                ):
                    self.assertEqual(hardware.sensors(self.root, mode), [])

    def test_unidentified_pci_parent_cannot_bypass_the_graphics_policy(self):
        parent = self.root / "devices/pci0000:00/0000:01:00.0"
        self.attach_chip(parent)
        for mode in hardware.MODES:
            with self.subTest(mode=mode):
                self.assertEqual(hardware.sensors(self.root, mode), [])
        self.put(parent / "class", "0x010802")
        self.put(parent / "power/runtime_status", "active")
        for mode in hardware.MODES:
            with self.subTest(mode=mode):
                rows = hardware.sensors(self.root, mode)
                self.assertEqual({row["value"] for row in rows}, {51, 880})

    def test_unreadable_pci_class_cannot_be_treated_as_safe(self):
        pci = self.root / "devices/pci0000:00/0000:01:00.0"
        self.put(pci / "class", "0x030000")
        self.attach_chip(pci / "auxiliary.1")
        original = Path.open

        def hidden(path, *args, **kwargs):
            if path == pci / "class":
                raise PermissionError()
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", hidden):
            self.assertEqual(hardware.sensors(self.root, "balanced"), [])

    def test_platform_drm_child_does_not_expose_telemetry_with_gpu_monitoring_off(self):
        self.attach_chip(self.root / "devices/platform/graphics/drm/card0/auxiliary.1")
        self.assertEqual(hardware.sensors(self.root, "off"), [])

    def test_broken_device_link_skips_the_chip_without_hiding_platform_sensors(self):
        chip = self.attach_chip(self.root / "devices/platform/board")
        (chip / "device").unlink()
        (chip / "device").symlink_to(chip / "missing", target_is_directory=True)
        good = self.root / "class/hwmon/hwmon8"
        self.put(good / "name", "coretemp")
        self.put(good / "temp1_input", "37000")
        rows = hardware.sensors(self.root, "balanced")
        self.assertEqual([(row["chip"], row["value"]) for row in rows], [("coretemp", 37)])

    def test_amd_active_status_allows_supported_counters(self):
        self.put(self.card / "vendor", "0x1002")
        self.put(self.card / "power/runtime_status", "active")
        self.put(self.card / "power/control", "on")
        self.put(self.card / "gpu_busy_percent", "0")
        self.put(self.card / "mem_info_vram_used", "2048")
        entry = hardware.gpus(self.root, "balanced")[0]
        self.assertEqual((entry["busy"], entry["dedicated_used"]), (0, 2048))

    def test_balanced_never_polls_wake_sensitive_counters_on_an_auto_managed_gpu(self):
        self.put(self.card / "power/runtime_status", "active")
        self.put(self.card / "mem_info_vram_used", 2048)
        self.put(self.card / "hwmon/hwmon1/temp1_input", 42000)
        for vendor in ("0x8086", "0x1002"):
            self.put(self.card / "vendor", vendor)
            for control in (None, "auto"):
                source = self.card / "power/control"
                if control is None:
                    source.unlink(missing_ok=True)
                else:
                    self.put(source, control)
                with (
                    self.subTest(vendor=vendor, control=control),
                    patch.object(hardware, "text", wraps=hardware.text) as read,
                    patch.object(hardware, "sensor_value", side_effect=AssertionError("sensor")),
                ):
                    entry = hardware.gpus(self.root, "balanced")[0]
                    accessed = {call.args[0].name for call in read.call_args_list}
                    self.assertEqual(
                        accessed
                        - {
                            "class",
                            "vendor",
                            "runtime_status",
                            "control",
                            "mem_info_vram_used",
                            "mem_info_vram_total",
                            "mem_info_gtt_used",
                            "mem_info_gtt_total",
                        },
                        set(),
                    )
                    self.assertIn("完整监控", entry["note"])
                    if vendor == "0x1002":
                        self.assertEqual(entry["dedicated_used"], 2048)

    def test_intel_actual_and_requested_clocks_are_independent_in_both_drivers(self):
        self.put(self.card / "vendor", "0x8086")
        self.put(self.card / "power/runtime_status", "active")
        for base, actual, requested in (
            (self.card.parent, "gt_act_freq_mhz", "gt_cur_freq_mhz"),
            (self.card.parent / "gt/gt0", "rps_act_freq_mhz", "rps_cur_freq_mhz"),
            (self.card / "tile0/gt0/freq0", "act_freq", "cur_freq"),
        ):
            with self.subTest(source=requested):
                self.put(base / requested, 1400)
                entry = hardware.gpus(self.root, "full")[0]
                self.assertIsNone(entry.get("frequency"))
                self.assertEqual(entry["requested_frequency"], 1400)
                self.put(base / actual, 900)
                entry = hardware.gpus(self.root, "full")[0]
                self.assertEqual(entry["frequency"], 900)
                rows = next(graphics({"cards": [entry]}, True, []))[1]
                labels = {name: value for name, value, _ in rows}
                self.assertEqual(labels["实际频率"], "900 MHz")
                self.assertEqual(labels["请求频率"], "1400 MHz")
                (base / requested).unlink()
                (base / actual).unlink()

    def test_intel_balanced_mode_defers_runtime_pm_even_when_last_state_was_active(self):
        self.put(self.card / "vendor", "0x8086")
        self.put(self.card / "power/runtime_status", "active")
        self.put(self.card / "power/control", "on")
        self.put(self.card / "tile0/gt0/freq0/cur_freq", 1700)
        self.put(self.card / "tile0/gt0/freq0/act_freq", 1150)
        with patch.object(hardware, "number", side_effect=AssertionError("unsafe access")):
            self.assertIn("完整监控", hardware.gpus(self.root, "balanced")[0]["note"])

    def test_no_hardware_access_for_unknown_or_sleeping_devices_in_default_modes(self):
        for vendor in ("0x1002", "0x8086", "0x10de"):
            self.put(self.card / "vendor", vendor)
            for status in ("suspending", "suspended", "resuming", "unsupported", "unknown"):
                self.put(self.card / "power/runtime_status", status)
                for mode in ("eco", "balanced"):
                    with (
                        self.subTest(vendor=vendor, mode=mode, status=status),
                        patch.object(hardware, "number", side_effect=AssertionError("sensor")),
                        patch.object(hardware, "sensor_value", side_effect=AssertionError("hwmon")),
                        patch.object(hardware, "vendor_query", side_effect=AssertionError("vendor")),
                    ):
                        entry = hardware.gpus(self.root, mode)[0]
                        self.assertIsNone(entry.get("busy"))
                        self.assertIsNone(entry.get("temperature"))

    def test_full_amd_mode_preserves_zero_and_discards_faulted_temperature(self):
        self.put(self.card / "vendor", "0x1002")
        self.put(self.card / "power/runtime_status", "active")
        self.put(self.card / "power/control", "auto")
        self.put(self.card / "gpu_busy_percent", 0)
        chip = self.card / "hwmon/hwmon3"
        self.put(chip / "freq1_input", 950_000_000)
        self.put(chip / "temp1_input", 0)
        self.put(chip / "power1_average", 4_820_000)
        entry = hardware.gpus(self.root, "full")[0]
        self.assertEqual(
            (entry["busy"], entry["frequency"], entry["temperature"], entry["watts"]), (0, 950, 0, 4.82)
        )
        self.put(chip / "temp1_fault", 1)
        self.assertIsNone(hardware.gpus(self.root, "full")[0]["temperature"])
        self.put(chip / "temp1_fault", 0)
        self.put(chip / "temp1_enable", 0)
        self.assertIsNone(hardware.gpus(self.root, "full")[0]["temperature"])

    def test_graphics_uses_enabled_power_channels_without_losing_a_real_zero(self):
        self.put(self.card / "vendor", "0x1002")
        self.put(self.card / "power/runtime_status", "active")
        first = self.card / "hwmon/hwmon1"
        second = self.card / "hwmon/hwmon2"
        self.put(first / "power1_average", 12_000_000)
        self.put(first / "power1_input", 11_000_000)
        self.put(first / "power1_enable", 0)
        self.put(second / "power1_input", 0)
        self.put(self.card / "hwmon/hwmon3/name", "other")
        entry = hardware.gpus(self.root, "full")[0]
        self.assertEqual((entry["watts"], entry["power_kind"]), (0, "瞬时"))
        self.put(first / "power1_enable", 1)
        entry = hardware.gpus(self.root, "full")[0]
        self.assertEqual((entry["watts"], entry["power_kind"]), (12, "平均"))

    def test_fallback_preserves_noncontiguous_core_ids_after_long_records(self):
        from unittest.mock import mock_open

        records = (
            "processor : 1\ncpu MHz : 800.0\n"
            + "flags : "
            + "x" * 20000
            + "\nprocessor : 23\ncpu MHz : 1200.0\n"
        )
        with patch("builtins.open", mock_open(read_data=records)):
            self.assertEqual(hardware.frequencies(self.root), {"cpu1": 800, "cpu23": 1200})

    def test_battery_does_not_mix_energy_and_charge(self):
        battery = self.root / "class/power_supply/BAT0"
        self.put(battery / "type", "Battery")
        self.put(battery / "energy_full", 42000)
        self.put(battery / "charge_full_design", 50000)
        self.assertIsNone(hardware.power(self.root)[0]["health"])
        self.put(battery / "energy_full_design", 60000)
        self.put(battery / "current_now", 2_000_000)
        self.put(battery / "voltage_now", 12_000_000)
        self.assertEqual(hardware.power(self.root)[0]["health"], 70)
        self.assertEqual(hardware.power(self.root)[0]["watts"], 24)

    def test_sensor_units_do_not_turn_unreadable_into_zero(self):
        chip = self.root / "class/hwmon/hwmon1"
        self.put(chip / "name", "coretemp")
        self.put(chip / "temp1_input", "34500")
        self.put(chip / "fan1_input", "invalid")
        data = hardware.sensors(self.root, "balanced")
        self.assertEqual(next(row for row in data if row["unit"] == "°C")["value"], 34.5)
        self.assertIsNone(next(row for row in data if row["unit"] == "RPM")["value"])

    def test_same_driver_and_channel_on_two_controllers_remain_distinguishable(self):
        for i in (0, 1):
            pci = self.root / f"devices/pci0000:00/0000:0{i + 2}:00.0"
            self.put(pci / "class", "0x010802")
            device = pci / "nvme" / f"nvme{i}"
            chip = device / "hwmon" / f"hwmon{i + 4}"
            self.put(chip / "name", "nvme")
            self.put(chip / "temp1_label", "Composite")
            self.put(chip / "temp1_input", 43000 + 14000 * i)
            (chip / "device").symlink_to(device, target_is_directory=True)
            visible = self.root / "class/hwmon" / chip.name
            visible.parent.mkdir(parents=True, exist_ok=True)
            visible.symlink_to(chip, target_is_directory=True)

        hw = {"sensors": hardware.sensors(self.root, "balanced"), "wall_ms": 123}
        rows = next(sensors(hw))[1]
        self.assertEqual([row[:2] for row in rows], [("Composite", "43.0 °C"), ("Composite", "57.0 °C")])
        for i, (_, _, detail) in enumerate(rows):
            self.assertIn(f"nvme{i}", detail)
            self.assertIn(f"hwmon{i + 4}", detail)
            self.assertIn("temp1_input", detail)
            self.assertNotIn(str(self.root), detail)
        self.assertEqual(sensor_context(hw), (None, None, None, 123))

    def test_platform_sensor_uses_only_kernel_channel_identifier_in_live_view(self):
        chip = self.attach_chip(self.root / "devices/platform/private-board-name")
        self.put(chip / "name", "coretemp")
        hw = {"sensors": hardware.sensors(self.root, "balanced"), "wall_ms": 456}
        rendered = str(list(sensors(hw)))
        self.assertIn("hwmon7", rendered)
        self.assertNotIn("private-board-name", str(hw))
        self.assertEqual(sensor_context(hw), (None, 51, None, 456))

    def test_absent_pack_and_invalid_capacity_do_not_report_a_charge(self):
        battery = self.root / "class/power_supply/BAT0"
        for key, value in {
            "type": "Battery",
            "present": 0,
            "capacity": 90,
            "status": "Charging",
            "energy_full": 46000,
            "energy_full_design": 49000,
            "power_now": 5000000,
        }.items():
            self.put(battery / key, value)
        row = hardware.power(self.root)[0]
        self.assertIsNone(row.get("capacity"))
        self.assertIsNone(row.get("health"))
        self.assertIsNone(row.get("watts"))
        self.assertIn("未安装", str(list(sensors({"power": [row]}))))
        self.put(battery / "present", 1)
        self.put(battery / "energy_full", -1)
        self.put(battery / "charge_full", 105)
        self.put(battery / "charge_full_design", 100)
        for level in (-1, 0, 100, 101):
            with self.subTest(level=level):
                self.put(battery / "capacity", level)
                row = hardware.power(self.root)[0]
                self.assertEqual(row["capacity"], level if 0 <= level <= 100 else None)
                self.assertEqual(row["health"], 105)
                self.assertEqual(row["watts"], 5)

    def test_hwmon_faults_disabled_inputs_and_zero_fans_are_distinct(self):
        chip = self.root / "class/hwmon/hwmon1"
        for key, value in {
            "name": "coretemp",
            "temp1_input": 92000,
            "temp1_enable": 0,
            "fan1_input": 720,
            "fan1_fault": 1,
            "fan2_input": 0,
            "fan3_input": -2,
            "temp2_input": -2500,
            "temp3_input": 320000,
            "temp4_aux_input": 99000,
        }.items():
            self.put(chip / key, value)
        reads = []
        original = Path.open

        def record(path, *args, **kwargs):
            reads.append(path.name)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", record):
            data = hardware.sensors(self.root, "balanced")
        self.assertNotIn("temp1_input", reads)
        self.assertNotIn("fan1_input", reads)
        by_name = {r["name"]: r for r in data}
        self.assertNotIn("temp4_aux", by_name)
        self.assertEqual(by_name["fan2"]["value"], 0)
        self.assertEqual(by_name["temp2"]["value"], -2.5)
        for name in ("temp1", "fan1", "fan3", "temp3"):
            self.assertIsNone(by_name[name]["value"])
        rendered = {k: (v, note) for k, v, note in next(sensors({"sensors": data}))[1]}
        self.assertIn("已停用", rendered["temp1"][1])
        self.assertIn("故障", rendered["fan1"][1])
        self.assertEqual(rendered["fan2"][0], "0 RPM")
        self.assertIn("范围", rendered["fan3"][1])

    def test_hwmon_access_refusal_and_invalid_flags_cannot_be_read_as_healthy(self):
        chip = self.root / "class/hwmon/hwmon4"
        for key in ("fan1_input", "fan2_input", "fan3_input"):
            self.put(chip / key, 1000)
        self.put(chip / "fan2_fault", "bad")
        original = Path.open

        def denied(path, *args, **kwargs):
            if path.name in ("fan1_input", "fan3_enable"):
                raise PermissionError()
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", denied):
            data = hardware.sensors(self.root, "balanced")
        self.assertEqual([r["value"] for r in data], [None] * 3)
        warnings = {r["name"]: r["reason"] for r in data}
        self.assertIn("权限", warnings["fan1"])
        self.assertIn("状态", warnings["fan2"])
        self.assertIn("权限", warnings["fan3"])

    def test_power_channels_distinguish_average_and_instantaneous_watts(self):
        chip = self.root / "class/hwmon/hwmon1"
        self.put(chip / "name", "testchip")
        self.put(chip / "power1_input", 0)
        self.put(chip / "power1_average", 1750000)
        self.put(chip / "power1_average_interval", 250)
        self.put(chip / "power1_label", "CPU")
        self.put(chip / "power2_average", 12500000)
        self.put(chip / "power3_average", 9900000)
        self.put(chip / "power3_enable", 0)
        data = hardware.sensors(self.root, "eco")
        readings = {row["source"]: row for row in data}
        self.assertEqual(
            set(readings), {"power1_input", "power1_average", "power2_average", "power3_average"}
        )
        self.assertEqual(readings["power1_input"]["value"], 0)
        self.assertEqual(readings["power1_average"]["value"], 1.75)
        self.assertEqual(readings["power2_average"]["value"], 12.5)
        self.assertIsNone(readings["power3_average"]["value"])
        rendered = str(list(sensors({"sensors": data})))
        self.assertIn("瞬时", rendered)
        self.assertIn("平均", rendered)
        self.assertIn("250 ms", rendered)

    def test_drm_units_and_identity(self):
        data = hardware.drm_record(
            "drm-driver: i915\ndrm-pdev: 0000:00:02.0\ndrm-client-id: 23\n"
            "drm-engine-render: 123 ns\ndrm-memory-system: 100 KiB\n"
        )
        self.assertEqual(data["engines"]["render"], 123)
        self.assertEqual(data["memory"]["system"], 102400)
        self.assertIsNone(hardware.drm_record("drm-driver: i915\n"))

    def test_standard_drm_resident_regions_override_legacy_aliases(self):
        entry = hardware.drm_record(
            "drm-pdev: 0000:01:00.0\ndrm-client-id: 2\n"
            "drm-resident-vram: 1024 KiB\ndrm-memory-vram: 12 MiB\n"
            "drm-resident-system: 1024\ndrm-engine-capacity-copy: 4\n"
        )
        self.assertEqual(entry["memory"], {"vram": 1048576, "system": 1024})
        self.assertEqual(entry["capacity"], {"copy": 4})

    def test_drm_cycle_clocks_do_not_become_memory_regions(self):
        entry = hardware.drm_record(
            "drm-pdev: 0000:01:00.0\ndrm-client-id: 11\n"
            "drm-cycles-video: 500\ndrm-total-cycles-video: 900\n"
            "drm-cycles-render: 4333\ndrm-maxfreq-render: 1700 MHz\n"
            "drm-maxfreq-compute: 900000 KHz\ndrm-maxfreq-copy: 1 kHz\n"
            "drm-maxfreq-unknown: 1 GHz\ndrm-cycles-invalid: 800 ns\n"
            "drm-total-vram: 80 MiB\ndrm-resident-vram: 40 MiB\ndrm-shared-vram: 25 MiB\n"
        )
        self.assertEqual(entry["cycles"], {"video": 500, "render": 4333})
        self.assertEqual(entry["total_cycles"], {"video": 900})
        self.assertEqual(entry["max_hz"], {"render": 1700000000, "compute": 900000000, "copy": 1000})
        self.assertEqual(entry["memory"], {"vram": 40 << 20})
        self.assertEqual(entry["shared"], {"vram": 25 << 20})
        self.assertEqual(entry["allocated"], {"vram": 80 << 20})

    def test_missing_sysfs_cpu_uses_individual_proc_fallback(self):
        from unittest.mock import mock_open

        self.put(self.root / "devices/system/cpu/cpu1/cpufreq/scaling_cur_freq", "1300500")
        records = "processor : 1\ncpu MHz : 800.0\nprocessor : 3\ncpu MHz : 1500.0\n"
        with patch("builtins.open", mock_open(read_data=records)):
            self.assertEqual(hardware.frequencies(self.root), {"cpu1": 1300.5, "cpu3": 1500})

    def test_mount_escape_only_decodes_octal_kernel_escapes(self):
        self.assertEqual(hardware.mount_name(r"/one\040two\134x"), "/one two\\x")

    def test_btrfs_mount_uses_verified_members_not_synthetic_filesystem_number(self):
        from unittest.mock import mock_open

        devices = self.root / "fs/btrfs/sample/devices"
        self.put(devices / "vda3/dev", "254:3")
        self.put(devices / "vdb1/dev", "254:17")
        self.put(self.root / "fs/btrfs/other/devices/vdc/dev", "254:32")
        info = "69 1 0:34 / / rw - btrfs /dev/vda3 rw,subvolid=5\n"
        with patch("builtins.open", mock_open(read_data=info)):
            mounts = hardware.mount_points(self.root)
        self.assertEqual(mounts[0]["device"], "0:34")
        self.assertEqual(mounts[0]["members"], {"vda3": "254:3", "vdb1": "254:17"})
        disks = {
            "a": {"name": "vda3", "major": 254, "minor": 3, "layer": "partition"},
            "b": {"name": "vdb1", "major": 254, "minor": 17, "layer": "partition"},
        }
        rows = list(storage({"disks": disks}, {"mounts": mounts}, True))[-1][1]
        self.assertIn("vda3、vdb1", rows[0][1])
        self.assertNotIn("0:34", rows[0][1])
        disks["b"]["name"] = "reused"
        rows = list(storage({"disks": disks}, {"mounts": mounts}, True))[-1][1]
        self.assertIn("待核对", rows[0][1])
        self.assertNotIn("reused", rows[0][1])

    def test_unverified_subvolume_source_does_not_identify_a_disk(self):
        from unittest.mock import mock_open

        self.put(self.root / "fs/btrfs/sample/devices/vda3/dev", "254:3")
        info = "69 1 0:34 / / rw - btrfs /private/vda3 rw\n"
        with patch("builtins.open", mock_open(read_data=info)):
            mounts = hardware.mount_points(self.root)
        self.assertNotIn("members", mounts[0])
        self.assertNotIn("private", str(mounts))
        row = next(storage({}, {"mounts": mounts}, True))[1][0]
        self.assertIn("未确认", row[1])
