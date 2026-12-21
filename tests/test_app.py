import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import battery_limit
import control_runner
import curve_control
import display_vrr
import power_mode
import screen_awake
import status_text
import temperature_status


class CurveControlTests(unittest.TestCase):
    def _valid_profiles(self):
        return {
            "quiet": [[60, 3150], [80, 4200]],
            "balanced": [[54, 3300], [78, 4500]],
            "cool": [[48, 3450], [72, 4500]],
            "performance": [[45, 3700], [69, 4500]],
        }

    def test_check_profiles_accepts_valid_curves(self):
        profiles = self._valid_profiles()
        profiles["cool"] = [[30, 0], [50, 2500], [72, 4500]]
        self.assertEqual(curve_control.check_profiles(profiles), profiles)

    def test_check_profiles_rejects_invalid_inputs(self):
        cases = [
            {"quiet": [[60, 3150], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3150]]},
            {**self._valid_profiles(), "quiet": [[60, 3150], [60, 3200]]},
            {**self._valid_profiles(), "quiet": [[29, 3150], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3150], [83, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3125], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, -50], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3500], [80, 3400]]},
            {**self._valid_profiles(), "quiet": [[True, 3150], [80, 4200]]},
        ]
        for bad in cases:
            with self.assertRaises(ValueError):
                curve_control.check_profiles(bad)

    def test_curve_rpm_interpolation_and_bounds(self):
        points = [[50, 3000], [60, 3500], [70, 4500]]
        self.assertIsNone(curve_control.curve_rpm(points, 49.9))
        self.assertEqual(curve_control.curve_rpm(points, 50), 3000)
        self.assertEqual(curve_control.curve_rpm(points, 55), 3250)
        self.assertEqual(curve_control.curve_rpm(points, 65), 4000)
        self.assertEqual(curve_control.curve_rpm(points, 90), 4500)

    def test_run_distinguishes_fan_off_from_firmware_handoff(self):
        profiles = self._valid_profiles()
        profiles["cool"] = [[40, 0], [50, 2500]]
        readings = [
            39900, 45000,  # Below the first point.
            40000, 45000,  # Fan-off point.
            40200, 45000,  # First positive step.
            40000, 45000,  # Back to fan-off.
            60000, 45000,  # 60°C CPU still uses low_target (no 60°C cutoff).
            40000, 60000,  # 60°C system still uses low_target.
            85000, 45000,  # Simulated driver ERANGE -> firmware cooling.
        ]
        target = mock.Mock()
        target.exists.return_value = True
        target.write_text.side_effect = [
            None, None, None, None, None, OSError(errno.ERANGE, "Out of range"),
        ]
        params = mock.MagicMock()
        params.__truediv__.side_effect = {"low_target": target, "target": mock.Mock()}.__getitem__
        with mock.patch.object(curve_control, "load_config", return_value={
            "active": "cool", "profiles": profiles,
        }), mock.patch.object(curve_control, "sensor", side_effect=readings), \
             mock.patch.object(curve_control, "signal"), \
             mock.patch.object(curve_control.select, "select",
                               side_effect=[None] * 6 + [KeyboardInterrupt]), \
             mock.patch.object(curve_control, "boost_deadline", return_value=0), \
             mock.patch.object(curve_control, "read_fan_rpm", return_value=0), \
             mock.patch.object(curve_control, "module_ready"), \
             mock.patch.object(curve_control, "fan_recovering", return_value=False), \
             mock.patch.object(curve_control, "firmware_control"), \
             mock.patch.object(curve_control, "PARAM", params), \
             mock.patch.object(curve_control, "STATUS"), \
             mock.patch.object(curve_control, "atomic_write") as publish:
            with self.assertRaises(KeyboardInterrupt):
                curve_control.run()

        self.assertEqual(target.write_text.call_args_list, [
            mock.call("0\n"), mock.call("50\n"), mock.call("0\n"),
            mock.call("2500\n"), mock.call("0\n"), mock.call("2500\n"),
        ])
        self.assertEqual([json.loads(call.args[1])["state"] for call in publish.call_args_list], [
            "Automatic", "Custom curve", "Custom curve", "Custom curve",
            "Custom curve", "Custom curve", "Firmware cooling",
        ])

    def test_load_status_detects_staleness(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp) / "status.json"
            status_file.write_text(json.dumps({
                "profile": "auto",
                "state": "Automatic",
                "updated_at": 50.0,
            }))
            with mock.patch.object(curve_control, "STATUS", status_file):
                with mock.patch.object(curve_control, "boottime", return_value=58.0):
                    self.assertEqual(curve_control.load_status()["profile"], "auto")
                with mock.patch.object(curve_control, "boottime", return_value=90.0):
                    self.assertEqual(curve_control.load_status(), {})

    def test_read_fan_rpm_fallback_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            devices = Path(tmp)
            with mock.patch.object(curve_control, "ACPI_DEVICES", devices), \
                 mock.patch.object(curve_control, "RPM", devices / "PNP0C0B:00" / "fan_speed_rpm"):
                self.assertIsNone(curve_control.read_fan_rpm())
                alt = devices / "PNP0C0B:01"
                alt.mkdir()
                (alt / "fan_speed_rpm").write_text("3200\n")
                self.assertEqual(curve_control.read_fan_rpm(), 3200)

    def test_read_hp_mode_fallback_on_unreadable_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = root / "platform-profile-1"
            device.mkdir()
            (device / "choices").write_text("cool quiet balanced performance\n")
            fallback = root / "hp_mode"
            fallback.write_text("balanced\n")
            with mock.patch.object(curve_control, "hp_profile_device", return_value=device), \
                 mock.patch.object(curve_control, "HP_MODE_FALLBACK", fallback):
                self.assertEqual(
                    curve_control.read_hp_mode(),
                    ("balanced", ["cool", "quiet", "balanced", "performance"]),
                )
                fallback.write_text("unknown\n")
                self.assertEqual(curve_control.read_hp_mode(), (None, ()))


class BatteryLimitTests(unittest.TestCase):
    def test_check_settings(self):
        battery_limit.check_settings(80, 5)
        battery_limit.check_settings(2, 1)
        battery_limit.check_settings(100, 99)
        for limit, hysteresis in [(1, 1), (101, 5), (80, 0), (80, 80), (True, 5), (80, False)]:
            with self.assertRaises(ValueError):
                battery_limit.check_settings(limit, hysteresis)

    def test_target_mode_hysteresis(self):
        self.assertFalse(battery_limit.target_mode(False, True, 95, True, 80, 5))
        self.assertFalse(battery_limit.target_mode(True, False, 95, True, 80, 5))
        self.assertFalse(battery_limit.target_mode(True, True, 75, True, 80, 5))
        self.assertFalse(battery_limit.target_mode(True, True, 77, False, 80, 5))
        self.assertTrue(battery_limit.target_mode(True, True, 77, True, 80, 5))
        self.assertTrue(battery_limit.target_mode(True, True, 80, False, 80, 5))

    def test_change_settings_hold_now_and_set_enable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "settings.json"
            bat = root / "BAT0"
            bat.mkdir()
            (bat / "capacity").write_text("64\n")
            with mock.patch.object(battery_limit, "CONFIG", config), \
                 mock.patch.object(battery_limit, "PREFERENCE", root / "enabled"), \
                 mock.patch.object(battery_limit, "battery_device", return_value=bat):
                battery_limit.change_settings(["hold-now"])
                self.assertEqual(
                    battery_limit.load_settings(),
                    {"enabled": True, "limit": 64, "hysteresis": 5},
                )
                (bat / "capacity").write_text("4\n")
                battery_limit.change_settings(["hold-now"])
                self.assertEqual(
                    battery_limit.load_settings(),
                    {"enabled": True, "limit": 4, "hysteresis": 3},
                )
                (bat / "capacity").write_text("1\n")
                with self.assertRaises(ValueError):
                    battery_limit.change_settings(["hold-now"])
                battery_limit.change_settings(["set-enable", "79", "4"])
                self.assertEqual(
                    battery_limit.load_settings(),
                    {"enabled": True, "limit": 79, "hysteresis": 4},
                )

    def test_status_detects_stale_runtime_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            config_file = root / "settings.json"
            config_file.write_text(json.dumps({"enabled": True, "limit": 80, "hysteresis": 5}))
            status_file.write_text(json.dumps({
                "paused": False,
                "state": "Automatic charging",
                "updated_at": 100.0,
            }))
            with mock.patch.object(battery_limit, "STATUS", status_file), \
                 mock.patch.object(battery_limit, "CONFIG", config_file), \
                 mock.patch.object(battery_limit, "NATIVE_LIMIT", root / "missing"), \
                 mock.patch.object(battery_limit, "BATTERY", root / "missing_bat"), \
                 mock.patch.object(battery_limit, "AC", root / "missing_ac"), \
                 mock.patch.object(battery_limit, "POWER_SUPPLY", root / "missing_ps"):
                with mock.patch.object(battery_limit, "boottime", return_value=110.0):
                    fresh = battery_limit.status()
                self.assertTrue(fresh["service_active"])
                with mock.patch.object(battery_limit, "boottime", return_value=200.0):
                    stale = battery_limit.status()
                self.assertFalse(stale["service_active"])
                self.assertIn("unresponsive", stale["state"])
                status_file.write_text("[]")
                bad = battery_limit.status()
                self.assertFalse(bad["service_active"])


class ControlRunnerTests(unittest.TestCase):
    def test_dispatch_ping_and_rejects_unknown_commands(self):
        control_runner.dispatch(["ping"])
        for bad in [
            "fan",
            [],
            ["fan"],
            ["fan", "select"],
            ["fan", "select", "quiet", "extra"],
            ["fan", "select", 123],
            ["battery", "run"],
            ["battery", "load-driver"],
            ["display", "rate", "48"],
            ["display", "vrr-enable", "extra"],
            ["power", "set-ac"],
            ["power", "set-battery", "balanced", "extra"],
            ["other", "enable"],
        ]:
            with self.assertRaises(ValueError):
                control_runner.dispatch(bad)


class TemperatureStatusTests(unittest.TestCase):
    def test_readings_parsing_and_sorting(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            hwmon = sysfs / "hwmon"
            entries = [
                ("hwmon0", "mt7921e", {"temp1_input": "43200"}),
                ("hwmon1", "BAT0", {"temp1_input": "30000"}),
                ("hwmon2", "nvme", {"temp1_input": "39100", "temp1_label": "Composite"}),
                ("hwmon3", "k10temp", {"temp1_input": "58600", "temp1_label": "Tctl"}),
                ("hwmon4", "amdgpu", {"temp1_input": "47400", "temp1_label": "edge"}),
                ("hwmon5", "acpitz", {"temp1_input": "200000"}),
            ]
            for name, driver, files in entries:
                device = hwmon / name
                device.mkdir(parents=True)
                (device / "name").write_text(driver + "\n")
                for filename, value in files.items():
                    (device / filename).write_text(value + "\n")
            result = temperature_status.readings(sysfs)
            self.assertEqual([r["kind"] for r in result], ["cpu", "gpu", "ssd", "wifi"])
            self.assertEqual(result[0], {"kind": "cpu", "label": "", "temperature": 58.6})
            self.assertEqual(result[2], {"kind": "ssd", "label": "", "temperature": 39.1})


class StatusTextTests(unittest.TestCase):
    def test_fan_decision_messages(self):
        self.assertIn("unavailable", status_text.fan_decision({}))
        self.assertIn("4,500 RPM", status_text.fan_decision({
            "state": "Fan Boost", "target": 4500, "boost": True,
        }))
        self.assertIn("3,650 RPM", status_text.fan_decision({
            "state": "Custom curve", "target": 3650, "boost": False,
        }))
        self.assertIn("0 RPM", status_text.fan_decision({
            "state": "Custom curve", "target": 0,
        }))
        self.assertIn("The custom curve requests 3,650 RPM.", status_text.fan_decision({
            "state": "Custom curve", "target": 3650, "boost": True,
        }))
        self.assertIn("below the first point", status_text.fan_decision({
            "state": "Automatic", "profile": "balanced", "target": 0,
        }))

    def test_charge_summary_and_combined_hard_soft_decisions(self):
        summary = status_text.charge_summary({
            "battery_status": "Charging",
            "capacity": 65,
            "online": True,
            "power_watts": 12.34,
        })
        self.assertEqual(summary, "Charging · 65% · Plugged in · 12.3 W")

        both_soft_lower = status_text.charge_decision({
            "service_active": True,
            "state": "Charging paused",
            "enabled": True,
            "paused": True,
            "online": True,
            "limit": 60,
            "hysteresis": 5,
            "capacity": 78,
            "battery_status": "Not charging",
            "native_limit": "on",
        })
        self.assertIn("Held by the custom soft limit at 60%", both_soft_lower)
        self.assertIn("HP hard 80% limit is also on.", both_soft_lower)

        both_soft_higher = status_text.charge_decision({
            "service_active": True,
            "state": "Automatic charging",
            "enabled": True,
            "paused": False,
            "online": True,
            "limit": 90,
            "hysteresis": 5,
            "capacity": 80,
            "battery_status": "Not charging",
            "native_limit": "on",
        })
        self.assertIn("Held by the HP hard 80% limit", both_soft_higher)
        self.assertIn("90%", both_soft_higher)

        inactive_with_native = status_text.charge_decision({
            "service_active": False,
            "native_limit": "on",
        })
        self.assertIn("HP hard 80% limit is enabled", inactive_with_native)


class MintAppletMetadataTests(unittest.TestCase):
    def test_cinnamon_applet_metadata_is_valid(self):
        meta_path = ROOT / "packaging/mint/cinnamon-applet/omnibook-thermal@omnibook/metadata.json"
        meta = json.loads(meta_path.read_text())
        self.assertEqual(meta["uuid"], "omnibook-thermal@omnibook")
        self.assertTrue((meta_path.parent / "applet.js").is_file())
        self.assertTrue((meta_path.parent / "stylesheet.css").is_file())
        self.assertTrue((meta_path.parent / "omnibook-fan-symbolic.svg").is_file())
        self.assertTrue((meta_path.parent / "icon.png").is_file())


class MintKernelHookTests(unittest.TestCase):
    kernel = "7.0.0-test"
    fan_module = "omnibook-fan-probe.ko"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.modules = self.root / "usr/local/lib/omnibook-fan-curves"
        self.write_file("usr/local/lib/omnibook-fan-curves/driver-src/Makefile")
        self.write_file(f"lib/modules/{self.kernel}/build/Makefile")
        self.write_file("sys/class/dmi/id/sys_vendor", "HP\n")
        self.write_file("sys/class/dmi/id/board_name", "8DA8\n")
        (self.root / "run").mkdir()
        self.stub("flock", "exit 0")
        self.stub("modinfo", """case "$2" in
            name) printf 'omnibook_fan_probe\n' ;;
            vermagic) printf '%s SMP\n' "$HOOK_KERNEL" ;;
            signer) if [ "$(cat "$3")" = signed ]; then printf 'Test MOK\n'; fi ;;
        esac""")

    def write_file(self, relative_path, content=""):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def stub(self, command, body):
        shell = shutil.which("sh")
        self.write_file(f"bin/{command}", f"#!{shell}\n{body}\n").chmod(0o755)

    def run_hook(self, name="kernel-postinst", maint_params=""):
        script = (ROOT / "packaging/mint" / name).read_text()
        for directory in ("/usr/local/lib", "/lib/modules", "/sys/", "/etc/systemd", "/run/"):
            script = script.replace(directory, f"{self.root}{directory}")
        script = script.replace(
            "export PATH=/usr/sbin:/usr/bin:/sbin:/bin",
            'export PATH="$HOOK_TEST_BIN:$PATH"',
        )
        hook = self.write_file(name, script)
        return subprocess.run(
            ["sh", str(hook), self.kernel],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HOOK_KERNEL": self.kernel,
                "HOOK_TEST_BIN": str(self.root / "bin"),
                "DEB_MAINT_PARAMS": maint_params,
            },
        )

    def test_mint_kernel_hooks_exist_and_parse(self):
        for name in ("kernel-postinst", "kernel-postrm"):
            hook = ROOT / "packaging/mint" / name
            self.assertTrue(hook.is_file())
            result = subprocess.run(["sh", "-n", str(hook)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_postinst_reports_setup_failure_without_failing_the_package(self):
        self.stub("make", "exit 1")
        self.stub("mktemp", "exit 1")
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("automatic module rebuild failed", result.stderr)

    def test_postinst_builds_and_reuses_a_module_without_secure_boot(self):
        self.stub("make", f"""build=${{3#M=}}
            printf built > "$build/{self.fan_module}"
        """)
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.modules / self.kernel / self.fan_module).read_text(), "built")
        self.stub("make", "exit 1")
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_postinst_requires_manual_signing_and_preserves_signed_modules(self):
        secure_boot = self.write_file(
            "sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
        )
        secure_boot.write_bytes(bytes((7, 0, 0, 0, 1)))
        self.stub("make", "exit 1")
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("requires manually building and signing", result.stderr)
        module = self.modules / self.kernel / self.fan_module
        self.assertFalse(module.exists())

        module.parent.mkdir()
        module.write_text("signed")
        os.utime(module, (1, 1))
        result = self.run_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(module.read_text(), "signed")

    def test_postrm_preserves_modules_during_same_release_package_upgrade(self):
        module_dir = self.modules / self.kernel
        module_dir.mkdir()
        self.stub("uname", "printf 'other-kernel\n'")
        result = self.run_hook("kernel-postrm", "upgrade 7.0.0-test.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(module_dir.exists())
        result = self.run_hook("kernel-postrm", "remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(module_dir.exists())


class DisplayVrrTests(unittest.TestCase):
    SAMPLE_XRANDR = (
        "Screen 0: minimum 320 x 200, current 2880 x 1800, maximum 16384 x 16384\n"
        "eDP connected primary 2880x1800+0+0 (normal left inverted right x axis y axis) 344mm x 215mm\n"
        "\tTearFree: auto \n"
        "\tvrr_capable: 1 \n"
        "   2880x1800    120.00 + 120.00*+  48.00  \n"
        "   1920x1200    120.00  \n"
        "HDMI-A-0 disconnected\n"
    )

    def test_parse_xrandr_props(self):
        parsed = display_vrr.parse_xrandr_props(self.SAMPLE_XRANDR)
        self.assertEqual(parsed["output"], "eDP")
        self.assertEqual(parsed["mode"], "2880x1800")
        self.assertEqual(parsed["rate"], 120)
        self.assertEqual(parsed["rates"], [48, 120])
        self.assertTrue(parsed["vrr_capable"])

    def test_update_drirc_preserves_other_apps_and_cleans_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            drirc = Path(tmp) / ".drirc"
            drirc.write_text(
                '<driconf><device>'
                '<application name="other" executable="other">'
                '<option name="vblank_mode" value="0" />'
                '</application></device></driconf>\n'
            )
            display_vrr.update_drirc(True, drirc)
            self.assertTrue(display_vrr.read_drirc_vrr(drirc))
            self.assertIn('executable="other"', drirc.read_text())

            display_vrr.update_drirc(False, drirc)
            self.assertFalse(display_vrr.read_drirc_vrr(drirc))
            self.assertIn('executable="other"', drirc.read_text())

            fresh = Path(tmp) / ".drirc-fresh"
            display_vrr.update_drirc(True, fresh)
            self.assertTrue(display_vrr.read_drirc_vrr(fresh))
            display_vrr.update_drirc(False, fresh)
            self.assertFalse(fresh.exists())

    def test_xorg_vrr_config_write_and_guarded_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "20-amdgpu-vrr.conf"
            display_vrr.write_xorg_vrr_config(True, conf)
            text = conf.read_text()
            self.assertIn('Option "VariableRefresh" "true"', text)
            self.assertNotIn("TearFree", text)
            self.assertEqual(display_vrr.read_xorg_vrr(conf), (True, False))

            display_vrr.write_xorg_vrr_config(False, conf)
            self.assertFalse(conf.exists())

            conf.write_text('Section "OutputClass"\nIdentifier "Custom"\nEndSection\n')
            with self.assertRaises(OSError):
                display_vrr.write_xorg_vrr_config(False, conf)

    def test_status_reports_active_and_relogin_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "20-amdgpu-vrr.conf"
            drirc = root / ".drirc"
            xorg_log = root / "Xorg.0.log"
            xorg_log.write_text("[ 10.0] (**) AMDGPU(0): VariableRefresh: disabled\n")
            hwmon = root / "hwmon"
            amd = hwmon / "hwmon0"
            amd.mkdir(parents=True)
            (amd / "name").write_text("amdgpu\n")
            (amd / "power1_average").write_text("4200000\n")
            info = display_vrr.parse_xrandr_props(self.SAMPLE_XRANDR)

            off_state = display_vrr.status(info, conf, drirc, (xorg_log,), hwmon)
            self.assertFalse(off_state["vrr_configured"])
            self.assertFalse(off_state["relogin_required"])
            self.assertEqual(off_state["apu_watts"], 4.2)
            self.assertIn("Fixed 120 Hz", off_state["decision"])

            display_vrr.write_xorg_vrr_config(True, conf)
            display_vrr.update_drirc(True, drirc)
            pending_state = display_vrr.status(info, conf, drirc, (xorg_log,), hwmon)
            self.assertTrue(pending_state["vrr_configured"])
            self.assertTrue(pending_state["relogin_required"])
            self.assertIn("Sign out and back in", pending_state["decision"])

            xorg_log.write_text("[ 10.0] (**) AMDGPU(0): VariableRefresh: enabled\n")
            active_state = display_vrr.status(info, conf, drirc, (xorg_log,), hwmon)
            self.assertFalse(active_state["relogin_required"])
            self.assertIn("Forced VRR active (48–120 Hz)", active_state["decision"])

    def test_set_rate_max_switches_only_when_below_max(self):
        called = []
        info_48 = {"output": "eDP", "mode": "2880x1800", "rate": 48, "rates": [48, 120]}
        self.assertTrue(display_vrr.set_rate_max(info_48, runner=called.append))
        self.assertEqual(called, ["120"])
        info_120 = {"output": "eDP", "mode": "2880x1800", "rate": 120, "rates": [48, 120]}
        self.assertFalse(display_vrr.set_rate_max(info_120, runner=called.append))
        self.assertEqual(called, ["120"])


class PowerModeTests(unittest.TestCase):
    def test_load_and_save_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "power-mode.json"
            self.assertEqual(
                power_mode.load_settings(config),
                {"battery": "power-saver", "ac": "balanced"},
            )
            power_mode.save_settings("ac", "performance", config)
            self.assertEqual(
                power_mode.load_settings(config),
                {"battery": "power-saver", "ac": "performance"},
            )
            with self.assertRaises(ValueError):
                power_mode.save_settings("battery", "turbo", config)

    def test_power_mode_sync_triggers_only_on_transitions_or_config_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "power-mode.json"
            sync = power_mode.PowerModeSync(config)
            sys_applied = []
            hp_applied = []
            with mock.patch.object(
                power_mode, "set_system_profile", side_effect=sys_applied.append
            ), mock.patch.object(
                power_mode, "sync_hp_mode_for_profile", side_effect=hp_applied.append
            ):
                # Initial battery state -> power-saver
                sync.step(online=False)
                self.assertEqual(sys_applied, ["power-saver"])
                self.assertEqual(hp_applied, ["power-saver"])
                # Steady state -> no redundant apply (respects manual overrides)
                sync.step(online=False)
                self.assertEqual(sys_applied, ["power-saver"])
                # Plugged in -> balanced
                sync.step(online=True)
                self.assertEqual(sys_applied, ["power-saver", "balanced"])
                # Config change while plugged in -> applies new AC setting
                power_mode.save_settings("ac", "performance", config)
                sync.step(online=True)
                self.assertEqual(sys_applied, ["power-saver", "balanced", "performance"])
                # Unplugged -> back to power-saver
                sync.step(online=False)
                self.assertEqual(sys_applied, ["power-saver", "balanced", "performance", "power-saver"])
                self.assertEqual(hp_applied, ["power-saver", "balanced", "performance", "power-saver"])

    def test_plug_unplug_resilience_never_crashes_on_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "power-mode.json"
            # Corrupt JSON config should fall back to defaults without crashing
            config.write_text("{broken json")
            sync = power_mode.PowerModeSync(config)
            hp_synced = []

            with mock.patch.object(
                power_mode, "set_system_profile", side_effect=OSError("ppd unavailable")
            ), mock.patch.object(
                power_mode, "sync_hp_mode_for_profile", side_effect=hp_synced.append
            ):
                # Rapid plug/unplug bounce even when powerprofilesctl fails
                self.assertEqual(sync.step(online=False), "power-saver")
                self.assertEqual(sync.step(online=True), "balanced")
                self.assertEqual(sync.step(online=False), "power-saver")
                self.assertEqual(sync.step(online=True), "balanced")
            # HP thermal mode still synced on every transition despite ppd failure
            self.assertEqual(hp_synced, ["power-saver", "balanced", "power-saver", "balanced"])

            # Missing/unreadable AC sysfs must return None without raising
            with mock.patch.object(power_mode, "read_ac_online", return_value=None):
                self.assertIsNone(sync.step())

            # Display rate-max on AC plug-in must not crash when xrandr is missing or fails
            # (KScreen is stubbed too so the test never touches a live Wayland display).
            with mock.patch.object(display_vrr, "query_xrandr", return_value=None), \
                 mock.patch.object(display_vrr, "query_kscreen", return_value=None):
                self.assertFalse(display_vrr.set_rate_max())
                display_vrr.main(["rate-max"])

            # Battery status & target_mode across plug/unplug with transient missing sysfs
            missing = root / "does-not-exist"
            with mock.patch.object(battery_limit, "STATUS", missing / "status.json"), \
                 mock.patch.object(battery_limit, "CONFIG", missing / "settings.json"), \
                 mock.patch.object(battery_limit, "PREFERENCE", missing / "enabled"), \
                 mock.patch.object(battery_limit, "NATIVE_LIMIT", missing / "native_limit"), \
                 mock.patch.object(battery_limit, "BATTERY", missing / "BAT0"), \
                 mock.patch.object(battery_limit, "AC", missing / "online"), \
                 mock.patch.object(battery_limit, "POWER_SUPPLY", missing):
                st = battery_limit.status()
                self.assertIsNone(st["online"])
                self.assertIsNone(st["battery_status"])
            # Unplugging releases pause immediately; plugging back in re-engages at limit
            self.assertFalse(battery_limit.target_mode(True, False, 80, True, 79, 4))
            self.assertTrue(battery_limit.target_mode(True, True, 80, False, 79, 4))
            self.assertFalse(battery_limit.target_mode(True, True, 75, True, 79, 4))


class ScreenAwakeTests(unittest.TestCase):
    def _fake_proc(self, root, pid, comm, state_char, ticks, cmdline_args):
        pdir = root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        # Fields 3..21 (19 fields) before field 22 (starttime)
        mid = " ".join(["1"] * 18)
        (pdir / "stat").write_text(f"{pid} ({comm}) {state_char} {mid} {ticks} 0 0\n")
        (pdir / "cmdline").write_bytes(b"\0".join(a.encode() for a in cmdline_args) + b"\0")

    def test_normalize_mode_and_format_remaining(self):
        self.assertEqual(screen_awake.normalize_mode("30min"), "30m")
        self.assertEqual(screen_awake.normalize_mode(" 1H "), "1h")
        self.assertEqual(screen_awake.normalize_mode("2h"), "2h")
        self.assertEqual(screen_awake.normalize_mode("Unlimited"), "unlimited")
        self.assertEqual(screen_awake.normalize_mode("inf"), "unlimited")
        self.assertEqual(screen_awake.normalize_mode("off"), "off")
        for bad in ("15m", "", "none", None, 30, True):
            with self.assertRaises(ValueError):
                screen_awake.normalize_mode(bad)

        self.assertEqual(screen_awake.format_remaining(None), "∞")
        self.assertEqual(screen_awake.format_remaining(0), "0m")
        self.assertEqual(screen_awake.format_remaining(1), "1m")
        self.assertEqual(screen_awake.format_remaining(59), "1m")
        self.assertEqual(screen_awake.format_remaining(61), "2m")
        self.assertEqual(screen_awake.format_remaining(1800), "30m")
        self.assertEqual(screen_awake.format_remaining(3540), "59m")
        self.assertEqual(screen_awake.format_remaining(3600), "1h")
        self.assertEqual(screen_awake.format_remaining(3601), "1h 1m")
        self.assertEqual(screen_awake.format_remaining(7140), "1h 59m")
        self.assertEqual(screen_awake.format_remaining(7200), "2h")

    def test_proc_verification_guards_against_pid_reuse_and_zombies(self):
        real_ticks = screen_awake.read_proc_start_ticks(os.getpid())
        self.assertIsInstance(real_ticks, int)
        self.assertGreaterEqual(real_ticks, 0)

        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            # Process name containing spaces and nested parentheses
            self._fake_proc(
                proc, 4242, "python (weird) 3", "S", 987654,
                ["/usr/bin/python3", "/usr/local/lib/omnibook-fan-curves/screen_awake.py", "hold", "1h", "/tmp/x"],
            )
            self.assertEqual(screen_awake.read_proc_start_ticks(4242, proc), 987654)
            self.assertTrue(screen_awake.is_holder_process(4242, 987654, proc))
            # PID reuse (different start_ticks) must be rejected
            self.assertFalse(screen_awake.is_holder_process(4242, 111111, proc))

            # Zombie process must be treated as dead
            self._fake_proc(proc, 4243, "python3", "Z", 987654, ["python3", "screen_awake.py", "hold"])
            self.assertIsNone(screen_awake.read_proc_start_ticks(4243, proc))
            self.assertFalse(screen_awake.is_holder_process(4243, 987654, proc))

            # Foreign process with same ticks must be rejected by cmdline check
            self._fake_proc(proc, 4244, "bash", "S", 987654, ["/bin/bash", "-l"])
            self.assertFalse(screen_awake.is_holder_process(4244, 987654, proc))

            # Malformed / missing / invalid PIDs never crash
            (proc / "4245").mkdir()
            (proc / "4245" / "stat").write_text("4245 (broken")
            self.assertIsNone(screen_awake.read_proc_start_ticks(4245, proc))
            for bad_pid in (-1, 0, True, "4242", None, 99999):
                self.assertIsNone(screen_awake.read_proc_start_ticks(bad_pid, proc))
                self.assertFalse(screen_awake.is_holder_process(bad_pid, 987654, proc))

    def test_inhibit_session_partial_failures_fd_release_and_idempotency(self):
        # Create a real OS pipe FD to verify steal_fds + os.close release without double-close
        r_fd, w_fd = os.pipe()
        self.addCleanup(lambda: os.close(w_fd))
        uninh_calls = []

        class FakeVariant:
            def __init__(self, sig, val):
                self.sig = sig
                self.val = val

            def unpack(self):
                return self.val

        class FakeGLib:
            Variant = FakeVariant

            @staticmethod
            def VariantType(sig):
                return sig

        class FakeFdList:
            def __init__(self, fds):
                self._fds = list(fds)

            def steal_fds(self):
                stolen = list(self._fds)
                self._fds.clear()
                return stolen

        class FakeSessionBus:
            def set_exit_on_close(self, _val):
                pass

            def is_closed(self):
                return False

            def call_sync(self, dest, _path, _iface, method, params, *_args):
                if dest == "org.gnome.SessionManager" and method == "Inhibit":
                    raise RuntimeError("session manager timeout")
                if dest == "org.freedesktop.ScreenSaver" and method == "Inhibit":
                    return FakeVariant("(u)", (77,))
                if dest == "org.freedesktop.ScreenSaver" and method == "UnInhibit":
                    uninh_calls.append(params.val)
                    raise RuntimeError("bus disconnected during release")
                raise AssertionError(f"Unexpected call {dest}.{method}")

        class FakeSystemBus:
            def call_with_unix_fd_list_sync(self, dest, _path, _iface, method, *_args):
                assert dest == "org.freedesktop.login1" and method == "Inhibit"
                return FakeVariant("(h)", (0,)), FakeFdList([r_fd])

        class FakeGio:
            class BusType:
                SESSION = 1
                SYSTEM = 2

            class DBusCallFlags:
                NONE = 0

            @staticmethod
            def bus_get_sync(bus_type, _cancellable):
                return FakeSessionBus() if bus_type == 1 else FakeSystemBus()

        session = screen_awake.InhibitSession(
            gio_loader=lambda: (FakeGio, FakeGLib),
            cli_acquirer=lambda: (_ for _ in ()).throw(AssertionError("CLI fallback not needed")),
        )
        backends = session.acquire()
        self.assertEqual(backends, ["screensaver", "logind"])
        # FD must still be open while session is held
        os.fstat(r_fd)

        # Release must close FD even though ScreenSaver.UnInhibit raises
        session.release()
        self.assertEqual(uninh_calls, [(77,)])
        with self.assertRaises(OSError):
            os.fstat(r_fd)

        # Calling release() again must be a safe no-op (no EBADF or duplicate UnInhibit)
        session.release()
        self.assertEqual(uninh_calls, [(77,)])

        # Fallback to systemd-inhibit CLI when PyGObject is unavailable
        cli_released = []
        fallback_session = screen_awake.InhibitSession(
            gio_loader=lambda: (None, None),
            cli_acquirer=lambda: (lambda: cli_released.append(True)),
        )
        self.assertEqual(fallback_session.acquire(), ["systemd-inhibit"])
        fallback_session.release()
        self.assertEqual(cli_released, [True])

        # Total failure (no D-Bus and no CLI) returns empty list cleanly
        empty_session = screen_awake.InhibitSession(
            gio_loader=lambda: (None, None),
            cli_acquirer=lambda: None,
        )
        self.assertEqual(empty_session.acquire(), [])

    def test_stop_holder_never_kills_foreign_pid_and_handles_races(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            proc = root / "proc"
            killed = []

            # Corrupt state.json -> cleaned up, no kill
            (state_dir / "state.json").write_text("{corrupt")
            self.assertFalse(screen_awake.stop_holder(state_dir, proc, kill_fn=lambda p, s: killed.append((p, s))))
            self.assertEqual(killed, [])
            self.assertFalse((state_dir / "state.json").exists())

            # PID reuse / foreign process -> cleaned up, NEVER killed
            self._fake_proc(proc, 5001, "sshd", "S", 22222, ["/usr/sbin/sshd"])
            (state_dir / "state.json").write_text(json.dumps({"pid": 5001, "start_ticks": 11111, "mode": "1h"}))
            self.assertFalse(screen_awake.stop_holder(state_dir, proc, kill_fn=lambda p, s: killed.append((p, s))))
            self.assertEqual(killed, [])

            # Race: valid holder exits right before SIGTERM (ProcessLookupError)
            self._fake_proc(proc, 5002, "python3", "S", 33333, ["python3", "screen_awake.py", "hold", "1h"])
            (state_dir / "state.json").write_text(json.dumps({"pid": 5002, "start_ticks": 33333, "mode": "1h"}))
            def raise_esrch(_pid, _sig):
                raise ProcessLookupError()
            self.assertTrue(screen_awake.stop_holder(state_dir, proc, kill_fn=raise_esrch))
            self.assertFalse((state_dir / "state.json").exists())

            # Unresponsive valid holder -> escalates from SIGTERM to SIGKILL
            self._fake_proc(proc, 5003, "python3", "S", 44444, ["python3", "screen_awake.py", "hold", "2h"])
            (state_dir / "state.json").write_text(json.dumps({"pid": 5003, "start_ticks": 44444, "mode": "2h"}))
            self.assertTrue(
                screen_awake.stop_holder(
                    state_dir, proc, kill_fn=lambda p, s: killed.append((p, s)), timeout=0.05
                )
            )
            self.assertEqual(killed, [(5003, screen_awake.signal.SIGTERM), (5003, screen_awake.signal.SIGKILL)])
            self.assertFalse((state_dir / "state.json").exists())

    def test_hold_mode_expiry_session_close_and_ownership_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "awake"

            # 1. No backend available -> writes ERR to ready pipe, raises OSError
            class EmptySession:
                backends = []
                def acquire(self):
                    return []
                def session_closed(self):
                    return False
                def release(self):
                    pass

            r_fd, w_fd = os.pipe()
            with self.assertRaises(OSError):
                screen_awake.hold_mode("30m", state_dir=state_dir, ready_fd=w_fd, session_factory=EmptySession)
            reply = os.read(r_fd, 4096)
            os.close(r_fd)
            self.assertTrue(reply.startswith(b"ERR:"))
            self.assertFalse((state_dir / "state.json").exists())

            # 2. Short expiry -> signals OK, releases inhibitor, removes state.json
            released = []
            class FakeSession:
                backends = ["logind"]
                def acquire(self):
                    return ["logind"]
                def session_closed(self):
                    return False
                def release(self):
                    released.append(True)

            r_fd, w_fd = os.pipe()
            with mock.patch.dict(screen_awake.MODES, {"30m": 0.05}):
                screen_awake.hold_mode(
                    "30m", state_dir=state_dir, ready_fd=w_fd,
                    session_factory=FakeSession, poll_seconds=0.02,
                )
            reply = os.read(r_fd, 4096)
            os.close(r_fd)
            self.assertEqual(reply, b"OK\n")
            self.assertEqual(released, [True])
            self.assertFalse((state_dir / "state.json").exists())

            # 3. Session bus closed mid-unlimited-hold -> exits cleanly and does not delete foreign state
            class ClosingSession:
                backends = ["session-manager"]
                def acquire(self):
                    return ["session-manager"]
                def session_closed(self):
                    # Simulate newer holder having replaced state.json before exit
                    (state_dir / "state.json").write_text(json.dumps({
                        "pid": 999999, "start_ticks": 1, "mode": "2h",
                    }))
                    return True
                def release(self):
                    released.append("closed")

            r_fd, w_fd = os.pipe()
            screen_awake.hold_mode(
                "unlimited", state_dir=state_dir, ready_fd=w_fd,
                session_factory=ClosingSession, poll_seconds=0.02,
            )
            reply = os.read(r_fd, 4096)
            os.close(r_fd)
            self.assertEqual(reply, b"OK\n")
            self.assertIn("closed", released)
            # Newer holder's state.json must still be intact
            self.assertEqual(json.loads((state_dir / "state.json").read_text())["pid"], 999999)

    def test_set_mode_symlink_guards_and_spawn_failure_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real"
            real_dir.mkdir()
            link_dir = root / "link"
            link_dir.symlink_to(real_dir)
            with self.assertRaises(OSError):
                screen_awake.set_mode("30m", state_dir=link_dir)

            # Spawn error must propagate without leaking FDs
            def failing_spawn(_mode, _dir, _fd):
                raise OSError("fork failed")
            with self.assertRaises(OSError):
                screen_awake.set_mode("30m", state_dir=real_dir, spawn_fn=failing_spawn)

            # Child reports ERR over readiness pipe
            class DummyProc:
                def __init__(self):
                    self.terminated = False
                def poll(self):
                    return None
                def terminate(self):
                    self.terminated = True
                def wait(self, timeout=None):
                    return 0

            dummy = DummyProc()
            def error_spawn(_mode, _dir, w_fd):
                os.write(w_fd, b"ERR:backend failed\n")
                return dummy
            with self.assertRaisesRegex(OSError, "backend failed"):
                screen_awake.set_mode("1h", state_dir=real_dir, spawn_fn=error_spawn)
            self.assertTrue(dummy.terminated)

    def test_status_resilience_and_real_isolated_subprocess_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "runtime"
            # Missing runtime dir must report clean off status
            off_st = screen_awake.status(state_dir=state_dir)
            self.assertFalse(off_st["active"])
            self.assertEqual(off_st["mode"], "off")

            # Build an isolated environment with fake systemd-inhibit CLI and shadowed gi module
            # so this test exercises real fork/exec/pipe/flock/proc/SIGTERM syscalls hermetically.
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_inhibit = fake_bin / "systemd-inhibit"
            fake_inhibit.write_text(
                f"#!{shutil.which('sh')}\n"
                "while [ \"$#\" -gt 0 ]; do\n"
                "  case \"$1\" in --*) shift ;; *) break ;; esac\n"
                "done\n"
                "exec \"$@\"\n"
            )
            fake_inhibit.chmod(0o755)
            fake_py = root / "py"
            fake_py.mkdir()
            (fake_py / "gi.py").write_text("raise ImportError('hermetic test')\n")

            env = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "PYTHONPATH": f"{fake_py}:{ROOT / 'app'}",
                "DBUS_SESSION_BUS_ADDRESS": "",
                "DBUS_SYSTEM_BUS_ADDRESS": "",
            }

            def run_isolated(*cmd_args):
                return subprocess.run(
                    [sys.executable, "-c",
                     "import json, sys, screen_awake; "
                     "op, sd = sys.argv[1], sys.argv[2]; "
                     "res = screen_awake.status(sd) if op == 'status' else screen_awake.set_mode(sys.argv[3], sd); "
                     "print(json.dumps(res))",
                     *cmd_args],
                    env=env, capture_output=True, text=True, timeout=10,
                )

            try:
                # Start 30m -> real background holder acquires fake systemd-inhibit
                r1 = run_isolated("set", str(state_dir), "30m")
                self.assertEqual(r1.returncode, 0, r1.stderr)
                st1 = json.loads(r1.stdout)
                self.assertTrue(st1["active"])
                self.assertEqual(st1["mode"], "30m")
                self.assertEqual(st1["backends"], ["systemd-inhibit"])
                pid1 = json.loads((state_dir / "state.json").read_text())["pid"]

                # Switch to 2h -> replaces old holder PID cleanly with new holder PID
                r2 = run_isolated("set", str(state_dir), "2h")
                self.assertEqual(r2.returncode, 0, r2.stderr)
                st2 = json.loads(r2.stdout)
                self.assertTrue(st2["active"])
                self.assertEqual(st2["mode"], "2h")
                pid2 = json.loads((state_dir / "state.json").read_text())["pid"]
                self.assertNotEqual(pid1, pid2)

                # Switch to unlimited
                r3 = run_isolated("set", str(state_dir), "unlimited")
                self.assertEqual(r3.returncode, 0, r3.stderr)
                st3 = json.loads(r3.stdout)
                self.assertTrue(st3["active"])
                self.assertEqual(st3["mode"], "unlimited")
                self.assertEqual(st3["remaining_text"], "∞")
                self.assertFalse(st3["oled_off"])

                # Switch panel mode to oled-off live while unlimited is running
                prefs_file = root / "prefs.json"
                r_oled = subprocess.run(
                    [sys.executable, "-c",
                     "import json, sys, screen_awake; "
                     "print(json.dumps(screen_awake.set_panel_mode('oled-off', sys.argv[1], prefs=sys.argv[2])))",
                     str(state_dir), str(prefs_file)],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(r_oled.returncode, 0, r_oled.stderr)
                st_oled = json.loads(r_oled.stdout)
                self.assertTrue(st_oled["active"])
                self.assertEqual(st_oled["mode"], "unlimited")
                self.assertTrue(st_oled["oled_off"])
                self.assertIn("OLED dims at 40s, off at 60s", st_oled["decision"])

                # Turn off -> sends real SIGTERM, removes state.json, status reports off
                r4 = run_isolated("set", str(state_dir), "off")
                self.assertEqual(r4.returncode, 0, r4.stderr)
                st4 = json.loads(r4.stdout)
                self.assertFalse(st4["active"])
                self.assertEqual(st4["mode"], "off")
                self.assertFalse((state_dir / "state.json").exists())
            finally:
                screen_awake.stop_holder(state_dir)

    def test_oled_idle_controller_dim_blank_wake_and_low_brightness_guard(self):
        idle_now = [0]
        brightness = [60]
        brightness_writes = []
        dpms_calls = [0]
        clock_now = [100.0]

        def set_bright(pct):
            brightness[0] = pct
            brightness_writes.append(pct)
            return True

        def do_dpms():
            dpms_calls[0] += 1
            return True

        ctrl = screen_awake.OledIdleController(
            get_idle_ms=lambda: idle_now[0],
            get_brightness=lambda: brightness[0],
            set_brightness=set_bright,
            dpms_off=do_dpms,
            dim_seconds=40,
            off_seconds=60,
            dim_percent=5,
            clock=lambda: clock_now[0],
        )

        # Active user -> stays on
        idle_now[0] = 10_000
        self.assertEqual(ctrl.step()[0], "on")
        self.assertEqual(brightness_writes, [])
        self.assertEqual(dpms_calls[0], 0)

        # 40s idle -> dims to 5% and remembers 60%
        idle_now[0] = 40_000
        self.assertEqual(ctrl.step()[0], "dimmed")
        self.assertEqual(brightness_writes, [5])
        self.assertEqual(ctrl.saved_brightness, 60)
        self.assertEqual(dpms_calls[0], 0)

        # 60s idle -> runs DPMS force off exactly once
        idle_now[0] = 60_000
        self.assertEqual(ctrl.step()[0], "off")
        self.assertEqual(dpms_calls[0], 1)

        # Still idle at 180s -> does NOT re-invoke DPMS off
        idle_now[0] = 180_000
        clock_now[0] = 220.0
        self.assertEqual(ctrl.step()[0], "off")
        self.assertEqual(dpms_calls[0], 1)

        # User moves mouse (idle drops to 200ms) -> restores exact 60% brightness
        idle_now[0] = 200
        self.assertEqual(ctrl.step()[0], "on")
        self.assertEqual(brightness_writes, [5, 60])
        self.assertIsNone(ctrl.saved_brightness)

        # Calling restore() twice is idempotent
        ctrl.restore()
        self.assertEqual(brightness_writes, [5, 60])

        # Low-brightness room (3% <= 5%): never brightens up to 5%, still turns panel off at 60s
        brightness[0] = 3
        brightness_writes.clear()
        idle_now[0] = 45_000
        self.assertEqual(ctrl.step()[0], "dimmed")
        self.assertEqual(brightness_writes, [])
        self.assertIsNone(ctrl.saved_brightness)
        idle_now[0] = 65_000
        self.assertEqual(ctrl.step()[0], "off")
        self.assertEqual(dpms_calls[0], 2)
        idle_now[0] = 100
        self.assertEqual(ctrl.step()[0], "on")
        self.assertEqual(brightness_writes, [])

    def test_oled_controller_and_dbus_helpers_resilient_to_syscall_failures(self):
        # 1. Idle monitor failing / returning bogus values never crashes
        for bad_fn in (
            lambda: (_ for _ in ()).throw(RuntimeError("dbus error")),
            lambda: None,
            lambda: -10,
            lambda: True,
        ):
            ctrl = screen_awake.OledIdleController(
                get_idle_ms=bad_fn,
                get_brightness=lambda: 50,
                set_brightness=lambda _p: True,
                dpms_off=lambda: True,
            )
            self.assertEqual(ctrl.step(), ("on", None))

        # 2. Brightness D-Bus failing does NOT block DPMS off, and DPMS retry respects cooldown
        clock_now = [10.0]
        dpms_results = [False, False, True]
        dpms_attempts = [0]

        def flaky_dpms():
            idx = min(dpms_attempts[0], len(dpms_results) - 1)
            dpms_attempts[0] += 1
            return dpms_results[idx]

        ctrl = screen_awake.OledIdleController(
            get_idle_ms=lambda: 70_000,
            get_brightness=lambda: (_ for _ in ()).throw(RuntimeError("power daemon absent")),
            set_brightness=lambda _p: (_ for _ in ()).throw(RuntimeError("write error")),
            dpms_off=flaky_dpms,
            dpms_cooldown=10.0,
            clock=lambda: clock_now[0],
        )
        # First tick tries DPMS -> fails -> stays dimmed
        self.assertEqual(ctrl.step()[0], "dimmed")
        self.assertEqual(dpms_attempts[0], 1)
        # 2s later -> within 10s cooldown -> does NOT spam xset
        clock_now[0] = 12.0
        self.assertEqual(ctrl.step()[0], "dimmed")
        self.assertEqual(dpms_attempts[0], 1)
        # 11s later -> retries DPMS -> fails again
        clock_now[0] = 21.0
        self.assertEqual(ctrl.step()[0], "dimmed")
        self.assertEqual(dpms_attempts[0], 2)
        # 11s later -> retries DPMS -> succeeds -> transitions to off
        clock_now[0] = 32.0
        self.assertEqual(ctrl.step()[0], "off")
        self.assertEqual(dpms_attempts[0], 3)
        # restore() never raises even if set_brightness raises
        ctrl.saved_brightness = 70
        ctrl.restore()
        self.assertEqual(ctrl.panel_state, "on")

        # 3. dpms_force_off() guards missing DISPLAY, missing xset, OSError, timeout, rc!=0
        self.assertFalse(screen_awake.dpms_force_off(env={}))
        self.assertFalse(screen_awake.dpms_force_off(env={"DISPLAY": ":0"}, which=lambda _c: None))
        self.assertFalse(screen_awake.dpms_force_off(
            env={"DISPLAY": ":0"}, which=lambda _c: "/usr/bin/xset",
            runner=lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("xset", 3)),
        ))
        self.assertFalse(screen_awake.dpms_force_off(
            env={"DISPLAY": ":0"}, which=lambda _c: "/usr/bin/xset",
            runner=lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "err"),
        ))
        self.assertTrue(screen_awake.dpms_force_off(
            env={"DISPLAY": ":0"}, which=lambda _c: "/usr/bin/xset",
            runner=lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "", ""),
        ))

        # 4. read_idle_ms falls back from Muffin to Mutter cleanly
        class FakeReply:
            def __init__(self, val):
                self._val = val
            def unpack(self):
                return (self._val,)

        class FakeBus:
            def call_sync(self, dest, *_args):
                if "Muffin" in dest:
                    raise RuntimeError("not cinnamon")
                if "Mutter" in dest:
                    return FakeReply(45000)
                if "Power" in dest:
                    return FakeReply(150)  # out of range -> clamped to 100
                raise RuntimeError("unexpected")

        class FakeGio:
            class DBusCallFlags:
                NONE = 0

        self.assertEqual(screen_awake.read_idle_ms(FakeBus(), FakeGio), 45000)
        self.assertEqual(screen_awake.read_brightness_percent(FakeBus(), FakeGio), 100)

    def test_hold_mode_oled_off_restores_brightness_before_session_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "awake"
            order = []

            class FakeSession:
                backends = ["session-manager", "logind"]
                def acquire(self):
                    return list(self.backends)
                def session_closed(self):
                    return False
                def release(self):
                    order.append("session_release")

            class FakeOled:
                def step(self):
                    order.append("oled_step")
                    return "dimmed", 45_000
                def next_poll_seconds(self, _idle, max_poll):
                    return min(0.02, max_poll)
                def restore(self):
                    order.append("oled_restore")

            r_fd, w_fd = os.pipe()
            with mock.patch.dict(screen_awake.MODES, {"30m": 0.05}):
                screen_awake.hold_mode(
                    "30m", state_dir=state_dir, ready_fd=w_fd,
                    session_factory=FakeSession, poll_seconds=0.02,
                    oled_off=True, oled_controller_factory=FakeOled,
                )
            reply = os.read(r_fd, 4096)
            os.close(r_fd)
            self.assertEqual(reply, b"OK\n")
            self.assertIn("oled_step", order)
            self.assertLess(order.index("oled_restore"), order.index("session_release"))

    def test_prefs_and_panel_mode_preserve_remaining_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefs = root / "config" / "screen-awake.json"
            self.assertEqual(screen_awake.load_prefs(prefs), {"oled_off": False})
            prefs.parent.mkdir(parents=True)
            prefs.write_text("{broken")
            self.assertEqual(screen_awake.load_prefs(prefs), {"oled_off": False})

            screen_awake.save_prefs(True, prefs)
            self.assertEqual(screen_awake.load_prefs(prefs), {"oled_off": True})

            link = root / "link.json"
            link.symlink_to(prefs)
            with self.assertRaises(OSError):
                screen_awake.save_prefs(False, link)
            with self.assertRaises(ValueError):
                screen_awake.normalize_panel_mode("invalid")

            # Switching panel mode while inactive only updates preference
            state_dir = root / "runtime"
            st = screen_awake.set_panel_mode("keep-bright", state_dir=state_dir, prefs=prefs)
            self.assertFalse(st["active"])
            self.assertFalse(st["oled_off"])

            # Switching panel mode while active forwards remaining duration instead of resetting
            captured = {}
            fake_active = {
                "available": True, "active": True, "mode": "1h", "oled_off": False,
                "expires_at": 5000.0,
            }
            def fake_set_mode(mode, **kwargs):
                captured["mode"] = mode
                captured.update(kwargs)
                return {"active": True, "mode": mode, "oled_off": kwargs["oled_off"]}

            with mock.patch.object(screen_awake, "status", return_value=fake_active), \
                 mock.patch.object(screen_awake, "boottime", return_value=4100.0), \
                 mock.patch.object(screen_awake, "set_mode", side_effect=fake_set_mode):
                res = screen_awake.set_panel_mode("oled-off", state_dir=state_dir, prefs=prefs)
            self.assertTrue(res["oled_off"])
            self.assertEqual(captured["mode"], "1h")
            self.assertTrue(captured["oled_off"])
            self.assertAlmostEqual(captured["duration_override"], 900.0, delta=0.1)


DISPLAY_KSCREEN_DOCTOR = display_vrr.kscreen_doctor


def _kscreen_sample(policy=2, current="1", preferred=("1", "2")):
    return {
        "outputs": [
            {
                "id": 1, "name": "eDP-1", "connected": True, "enabled": True,
                "currentModeId": current, "preferredModes": list(preferred),
                "vrrPolicy": policy,
                "modes": [
                    {"id": "1", "name": "2880x1800@120", "refreshRate": 120.0009994506836,
                     "size": {"width": 2880, "height": 1800}},
                    {"id": "2", "name": "2880x1800@120", "refreshRate": 120.0,
                     "size": {"width": 2880, "height": 1800}},
                    {"id": "3", "name": "2880x1800@48", "refreshRate": 48.000999450683594,
                     "size": {"width": 2880, "height": 1800}},
                    {"id": "4", "name": "1920x1200@120", "refreshRate": 120.0,
                     "size": {"width": 1920, "height": 1200}},
                    {"id": "15", "name": "1600x1200@60", "refreshRate": 59.869,
                     "size": {"width": 1600, "height": 1200}},
                ],
            },
            {"id": 70, "name": "HDMI-A-1", "connected": True, "enabled": True,
             "currentModeId": "1", "vrrPolicy": 1,
             "modes": [{"id": "1", "refreshRate": 60.0, "size": {"width": 1920, "height": 1080}}]},
        ],
        "screen": {"id": 0},
    }


class DisplayKScreenTests(unittest.TestCase):
    KSCREEN_OUTPUTS = (
        "\x1b[01;32mOutput: \x1b[0;0m1 eDP-1 2922a89c\n\tenabled\n\tconnected\n"
        "\tModes:  1:2880x1800@120.00*!  3:2880x1800@48.00\n\tVrr: Automatic\n"
        "Output: 70 HDMI-A-1 abc\n\tVrr: incapable\n"
    )

    def setUp(self):
        # Never let a test reach the real kscreen-doctor/xrandr or the root socket.
        patches = [
            mock.patch.object(display_vrr, "kscreen_doctor", return_value="/fake/kscreen-doctor"),
            mock.patch.object(display_vrr.subprocess, "run",
                              side_effect=AssertionError("unexpected subprocess")),
            mock.patch.object(control_runner, "request",
                              side_effect=AssertionError("root control socket must not be used")),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_parse_kscreen_json_selects_edp_current_size_and_preferred_modes(self):
        info = display_vrr.parse_kscreen_json(json.dumps(_kscreen_sample()))
        self.assertEqual(info["output"], "eDP-1")
        self.assertEqual(info["output_id"], "1")
        self.assertEqual(info["mode"], "2880x1800")
        self.assertEqual(info["rate"], 120)
        self.assertEqual(info["rates"], [48, 120])
        # 120.001 Hz (id 1) and 120 Hz (id 2) round alike: first preferred mode wins.
        self.assertEqual(info["mode_ids"], {"48": "3", "120": "1"})
        self.assertEqual(info["current_mode_id"], "1")
        self.assertEqual(info["vrr_policy"], "automatic")
        self.assertTrue(info["vrr_capable"])

        reordered = display_vrr.parse_kscreen_json(_kscreen_sample(preferred=("2", "1")))
        self.assertEqual(reordered["mode_ids"]["120"], "2")
        # Without preferred modes the closest refresh rate wins (120.0 over 120.001).
        closest = display_vrr.parse_kscreen_json(_kscreen_sample(preferred=()))
        self.assertEqual(closest["mode_ids"]["120"], "2")
        at_48 = display_vrr.parse_kscreen_json(_kscreen_sample(current="3"))
        self.assertEqual(at_48["rate"], 48)
        self.assertEqual(at_48["mode_ids"]["120"], "1")

    def test_vrr_policy_mapping_and_invalid_values(self):
        for value, policy in ((0, "never"), (1, "always"), (2, "automatic")):
            info = display_vrr.parse_kscreen_json(_kscreen_sample(policy=value))
            self.assertEqual(info["vrr_policy"], policy)
            self.assertTrue(info["vrr_capable"])
        for value in (3, -1, True, "1", None):
            info = display_vrr.parse_kscreen_json(_kscreen_sample(policy=value))
            self.assertIsNone(info["vrr_policy"])
            self.assertFalse(info["vrr_capable"])

    def test_parse_kscreen_json_rejects_unusable_outputs(self):
        self.assertIsNone(display_vrr.parse_kscreen_json("{not json"))
        self.assertIsNone(display_vrr.parse_kscreen_json("[]"))
        self.assertIsNone(display_vrr.parse_kscreen_json({"outputs": "bad"}))
        for change in ({"connected": False}, {"enabled": False}, {"name": "DP-1"},
                       {"currentModeId": "99"}, {"modes": [{"id": "1"}]}):
            sample = _kscreen_sample()
            sample["outputs"][0].update(change)
            self.assertIsNone(display_vrr.parse_kscreen_json(sample), change)

    def test_parse_kscreen_vrr_capability(self):
        parse = display_vrr.parse_kscreen_vrr_capability
        self.assertTrue(parse(self.KSCREEN_OUTPUTS, "eDP-1"))
        self.assertFalse(parse(self.KSCREEN_OUTPUTS, "HDMI-A-1"))
        self.assertIsNone(parse(self.KSCREEN_OUTPUTS, "DP-9"))
        self.assertIsNone(parse("", "eDP-1"))

    def test_backend_detection(self):
        detect = display_vrr.detect_backend
        self.assertEqual(detect({"XDG_SESSION_TYPE": "wayland"}), "kscreen")
        self.assertEqual(detect({"WAYLAND_DISPLAY": "wayland-0"}), "kscreen")
        self.assertEqual(detect({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}), "x11")
        self.assertEqual(detect({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "w"}), "x11")
        self.assertEqual(detect({}), "x11")
        self.assertEqual(detect({"XDG_SESSION_TYPE": "wayland",
                                 "OMNIBOOK_DISPLAY_BACKEND": "x11"}), "x11")
        self.assertEqual(detect({"OMNIBOOK_DISPLAY_BACKEND": "KScreen"}), "kscreen")
        with mock.patch.object(display_vrr, "kscreen_doctor", return_value=None):
            self.assertEqual(detect({"XDG_SESSION_TYPE": "wayland"}), "x11")

    def test_kscreen_doctor_fallback_path(self):
        real = DISPLAY_KSCREEN_DOCTOR  # setUp stubs display_vrr.kscreen_doctor
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "kscreen-doctor"
            tool.write_text("#!/bin/sh\n")
            with mock.patch.object(display_vrr.shutil, "which", return_value="/usr/bin/kscreen-doctor"):
                self.assertEqual(real(), "/usr/bin/kscreen-doctor")
            with mock.patch.object(display_vrr.shutil, "which", return_value=None), \
                 mock.patch.object(display_vrr, "KSCREEN_DOCTOR_FALLBACK", str(tool)):
                self.assertIsNone(real())  # not executable yet
                tool.chmod(0o755)
                self.assertEqual(real(), str(tool))
            with mock.patch.object(display_vrr.shutil, "which", return_value=None), \
                 mock.patch.object(display_vrr, "KSCREEN_DOCTOR_FALLBACK", None):
                self.assertIsNone(real())

    def test_query_xrandr_ignores_xwayland(self):
        env = {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(display_vrr.shutil, "which",
                               side_effect=AssertionError("xrandr must not run on Wayland")):
            self.assertIsNone(display_vrr.query_xrandr())

    def _recording_runner(self, responses=None):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            stdout = (responses or {}).get(args[-1], "")
            return subprocess.CompletedProcess(args, 0, stdout, "")
        return calls, fake_run

    def test_query_and_apply_use_wayland_qt_platform(self):
        calls, fake_run = self._recording_runner({
            "-j": json.dumps(_kscreen_sample()), "-o": self.KSCREEN_OUTPUTS})
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "xcb"}):
            info = display_vrr.query_kscreen()
        self.assertEqual(info["vrr_policy"], "automatic")
        self.assertEqual([args for args, _ in calls],
                         [["/fake/kscreen-doctor", "-j"], ["/fake/kscreen-doctor", "-o"]])
        self.assertTrue(all(kw["env"]["QT_QPA_PLATFORM"] == "wayland" for _, kw in calls))

        sample = _kscreen_sample()
        sample["outputs"][0]["vrrPolicy"] = 2
        _, fake_run = self._recording_runner({
            "-j": json.dumps(sample), "-o": self.KSCREEN_OUTPUTS.replace("Automatic", "incapable")})
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=fake_run):
            self.assertFalse(display_vrr.query_kscreen()["vrr_capable"])

        def failing_run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, 5)
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=failing_run):
            self.assertIsNone(display_vrr.query_kscreen())
        with mock.patch.object(display_vrr, "kscreen_doctor", return_value=None):
            self.assertIsNone(display_vrr.query_kscreen())

    def test_set_kscreen_rate_switches_mode_and_verifies(self):
        info = display_vrr.parse_kscreen_json(_kscreen_sample())
        switched = display_vrr.parse_kscreen_json(_kscreen_sample(current="3"))
        calls, fake_run = self._recording_runner()
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=fake_run):
            self.assertTrue(display_vrr.set_kscreen_rate(48, info, query=lambda: switched))
            self.assertEqual(calls[-1][0], ["/fake/kscreen-doctor", "output.eDP-1.mode.3"])
            # Already at the requested rate: no kscreen-doctor call, no mode flicker.
            self.assertFalse(display_vrr.set_kscreen_rate(120, info, query=lambda: info))
            self.assertEqual(len(calls), 1)
            with self.assertRaises(ValueError):
                display_vrr.set_kscreen_rate(60, info, query=lambda: info)
            # kscreen-doctor exits 0 even when nothing changed: verification catches it.
            with self.assertRaises(OSError):
                display_vrr.set_kscreen_rate(48, info, query=lambda: info)
            with self.assertRaises(OSError):
                display_vrr.set_kscreen_rate(48, None, query=lambda: None)

    def test_set_kscreen_vrr_policy_applies_and_verifies(self):
        info = display_vrr.parse_kscreen_json(_kscreen_sample(policy=2))
        calls, fake_run = self._recording_runner()
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=fake_run):
            for requested, kscreen_value, expected in (("never", 0, "never"), ("on", 1, "always"),
                                                       ("Always", 1, "always")):
                after = display_vrr.parse_kscreen_json(_kscreen_sample(policy=kscreen_value))
                self.assertTrue(display_vrr.set_kscreen_vrr_policy(requested, info, query=lambda: after))
                self.assertEqual(calls[-1][0], ["/fake/kscreen-doctor", f"output.eDP-1.vrrpolicy.{expected}"])
            count = len(calls)
            self.assertFalse(display_vrr.set_kscreen_vrr_policy("auto", info, query=lambda: info))
            self.assertEqual(len(calls), count)
            with self.assertRaises(ValueError):
                display_vrr.set_kscreen_vrr_policy("sometimes", info, query=lambda: info)
            with self.assertRaises(OSError):
                display_vrr.set_kscreen_vrr_policy("never", info, query=lambda: info)
            incapable = dict(info, vrr_capable=False)
            with self.assertRaises(OSError):
                display_vrr.set_kscreen_vrr_policy("never", incapable, query=lambda: incapable)
            self.assertEqual(len(calls), count + 1)

    def test_apply_kscreen_output_name_validation(self):
        calls, fake_run = self._recording_runner()
        with mock.patch.object(display_vrr.subprocess, "run", side_effect=fake_run):
            display_vrr.apply_kscreen({"output": "eDP.1", "output_id": "7"}, "vrrpolicy.never")
            self.assertEqual(calls[-1][0][-1], "output.7.vrrpolicy.never")
            with self.assertRaises(OSError):
                display_vrr.apply_kscreen({"output": "bad name", "output_id": None}, "mode.1")
        with mock.patch.object(display_vrr, "kscreen_doctor", return_value=None):
            with self.assertRaises(OSError):
                display_vrr.apply_kscreen({"output": "eDP-1"}, "mode.1")

    def test_status_kscreen_keeps_legacy_keys_and_reports_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            hwmon = Path(tmp)
            legacy = {"available", "output", "mode", "rate", "rates", "vrr_capable", "xorg_vrr",
                      "drirc_vrr", "vrr_configured", "vrr_session_enabled", "relogin_required",
                      "tearfree_false", "apu_watts", "summary", "decision"}
            info = display_vrr.parse_kscreen_json(_kscreen_sample(policy=2))
            state = display_vrr.status(kscreen_info=info, hwmon_root=hwmon)
            self.assertTrue(legacy <= set(state))
            self.assertEqual(state["backend"], "kscreen")
            self.assertEqual(state["vrr_policy"], "automatic")
            self.assertEqual(state["vrr_policies"], ["never", "automatic", "always"])
            self.assertTrue(state["vrr_configured"])
            self.assertFalse(state["relogin_required"])
            self.assertEqual(state["summary"], "2880x1800 · 120 Hz · VRR Auto")
            self.assertIn("Adaptive Sync automatic (48–120 Hz", state["decision"])

            never_48 = display_vrr.parse_kscreen_json(_kscreen_sample(policy=0, current="3"))
            state = display_vrr.status(kscreen_info=never_48, hwmon_root=hwmon)
            self.assertFalse(state["vrr_configured"])
            self.assertIn("Fixed 48 Hz battery saver (Adaptive Sync off)", state["decision"])
            always_48 = display_vrr.parse_kscreen_json(_kscreen_sample(policy=1, current="3"))
            state = display_vrr.status(kscreen_info=always_48, hwmon_root=hwmon)
            self.assertIn("Switch to 120 Hz for 48–120 Hz Adaptive Sync", state["decision"])
            always = display_vrr.parse_kscreen_json(_kscreen_sample(policy=1))
            state = display_vrr.status(kscreen_info=always, hwmon_root=hwmon)
            self.assertIn("Adaptive Sync always on", state["decision"])
            incapable = display_vrr.parse_kscreen_json(_kscreen_sample(policy=None))
            state = display_vrr.status(kscreen_info=incapable, hwmon_root=hwmon)
            self.assertEqual(state["vrr_policies"], [])
            self.assertIn("does not report Adaptive Sync", state["decision"])

            with mock.patch.object(display_vrr, "query_kscreen", return_value=None):
                missing = display_vrr.status(backend="kscreen", hwmon_root=hwmon)
            self.assertFalse(missing["available"])
            self.assertEqual(missing["backend"], "kscreen")
            self.assertEqual(missing["summary"], "Display unavailable")
            self.assertIn("KScreen", missing["decision"])

            with mock.patch.object(display_vrr, "detect_backend", return_value="kscreen"), \
                 mock.patch.object(display_vrr, "query_kscreen", return_value=info), \
                 mock.patch.object(display_vrr, "query_xrandr",
                                   side_effect=AssertionError("no xrandr on KDE Wayland")):
                self.assertEqual(display_vrr.status(hwmon_root=hwmon)["backend"], "kscreen")

    def test_x11_status_reports_backend_and_nixos_toggle(self):
        info = display_vrr.parse_xrandr_props(DisplayVrrTests.SAMPLE_XRANDR)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = (info, root / "conf", root / "drirc", (root / "log",), root)
            with mock.patch.object(display_vrr, "is_nixos", return_value=False):
                state = display_vrr.status(*args)
            self.assertEqual(state["backend"], "x11")
            self.assertIsNone(state["vrr_policy"])
            self.assertEqual(state["vrr_policies"], [])
            self.assertTrue(state["vrr_toggle"])
            with mock.patch.object(display_vrr, "is_nixos", return_value=True):
                self.assertFalse(display_vrr.status(*args)["vrr_toggle"])

    def test_is_nixos_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = root / "os-release"
            with mock.patch.object(display_vrr, "NIXOS_MARKER", root / "NIXOS"), \
                 mock.patch.object(display_vrr, "OS_RELEASE", release):
                self.assertFalse(display_vrr.is_nixos())
                release.write_text('NAME="Linux Mint"\nID=linuxmint\nID_LIKE="ubuntu debian"\n')
                self.assertFalse(display_vrr.is_nixos())
                release.write_text('NAME=NixOS\nID=nixos\n')
                self.assertTrue(display_vrr.is_nixos())
                release.unlink()
                (root / "NIXOS").touch()
                self.assertTrue(display_vrr.is_nixos())

    def test_set_rate_max_kscreen(self):
        at_48 = display_vrr.parse_kscreen_json(_kscreen_sample(current="3"))
        called = []
        self.assertTrue(display_vrr.set_rate_max(kscreen_info=at_48, runner=called.append))
        self.assertEqual(called, ["120"])
        with mock.patch.object(display_vrr, "set_kscreen_rate") as setter:
            self.assertTrue(display_vrr.set_rate_max(kscreen_info=at_48))
            setter.assert_called_once_with(120, at_48)
        at_120 = display_vrr.parse_kscreen_json(_kscreen_sample())
        self.assertFalse(display_vrr.set_rate_max(kscreen_info=at_120, runner=called.append))
        with mock.patch.object(display_vrr, "detect_backend", return_value="kscreen"), \
             mock.patch.object(display_vrr, "query_kscreen", return_value=at_48), \
             mock.patch.object(display_vrr, "set_kscreen_rate") as setter:
            display_vrr.main(["rate-max"])
            setter.assert_called_once_with(120, at_48)

    def test_main_on_kde_never_uses_root_socket_xorg_or_drirc(self):
        guards = [
            mock.patch.object(display_vrr, "detect_backend", return_value="kscreen"),
            mock.patch.object(display_vrr.os, "geteuid", return_value=1000),
            mock.patch.object(display_vrr, "update_drirc",
                              side_effect=AssertionError("no ~/.drirc on KDE")),
            mock.patch.object(display_vrr, "write_xorg_vrr_config",
                              side_effect=AssertionError("no Xorg config on KDE")),
            mock.patch.object(display_vrr, "set_kscreen_vrr_policy"),
            mock.patch.object(display_vrr, "set_kscreen_rate"),
        ]
        for patcher in guards:
            patcher.start()
        try:
            display_vrr.main(["vrr-enable"])
            display_vrr.main(["vrr-disable"])
            display_vrr.main(["vrr-policy", "automatic"])
            display_vrr.main(["rate", "48"])
            self.assertEqual([c.args for c in display_vrr.set_kscreen_vrr_policy.call_args_list],
                             [("always",), ("never",), ("automatic",)])
            display_vrr.set_kscreen_rate.assert_called_once_with(48)
            with self.assertRaises(ValueError):
                display_vrr.main(["rate", "fast"])
            with self.assertRaises(ValueError):
                display_vrr.main(["vrr-policy", "bogus"])
            with self.assertRaises(ValueError):
                display_vrr.main(["vrr-policy"])
        finally:
            for patcher in reversed(guards):
                patcher.stop()

    def test_main_x11_paths_keep_legacy_behaviour_and_guard_nixos(self):
        with mock.patch.object(display_vrr, "detect_backend", return_value="x11"), \
             mock.patch.object(display_vrr.os, "geteuid", return_value=1000):
            with self.assertRaises(OSError):
                display_vrr.main(["vrr-policy", "always"])
            with mock.patch.object(display_vrr, "is_nixos", return_value=True), \
                 mock.patch.object(display_vrr, "update_drirc",
                                   side_effect=AssertionError("must fail before drirc")):
                with self.assertRaises(OSError) as raised:
                    display_vrr.main(["vrr-enable"])
                self.assertIn("services.xserver.deviceSection", str(raised.exception))
            with mock.patch.object(display_vrr, "is_nixos", return_value=False), \
                 mock.patch.object(control_runner, "request", side_effect=None) as request, \
                 mock.patch.object(display_vrr, "update_drirc") as drirc:
                display_vrr.main(["vrr-enable"])
                request.assert_called_once_with("display", ["vrr-enable"])
                drirc.assert_called_once_with(True)
        with mock.patch.object(display_vrr.os, "geteuid", return_value=0), \
             mock.patch.object(display_vrr, "detect_backend",
                               side_effect=AssertionError("root path is X11-only")):
            with mock.patch.object(display_vrr, "is_nixos", return_value=True), \
                 mock.patch.object(display_vrr, "write_xorg_vrr_config",
                                   side_effect=AssertionError("NixOS /etc is declarative")):
                with self.assertRaises(OSError):
                    display_vrr.main(["vrr-disable"])
            with mock.patch.object(display_vrr, "is_nixos", return_value=False), \
                 mock.patch.object(display_vrr, "write_xorg_vrr_config") as write:
                display_vrr.main(["vrr-disable"])
                write.assert_called_once_with(False)

    def test_control_runner_never_accepts_vrr_policy(self):
        for bad in (["display", "vrr-policy", "never"], ["display", "rate-max"]):
            with self.assertRaises(ValueError):
                control_runner.dispatch(bad)


class DaemonSandboxTests(unittest.TestCase):
    def test_can_load_modules_reads_effective_capabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp) / "status"
            status_file.write_text("Name:\tpython3\nCapEff:\t000001ffffffffff\n")
            self.assertTrue(curve_control.can_load_modules(status_file))
            status_file.write_text("CapEff:\t0000000000000000\n")
            self.assertFalse(curve_control.can_load_modules(status_file))
            status_file.write_text(f"CapEff:\t{1 << 16:016x}\n")
            self.assertTrue(curve_control.can_load_modules(status_file))
            status_file.write_text("CapEff:\tzz\n")
            self.assertFalse(curve_control.can_load_modules(status_file))
            self.assertFalse(curve_control.can_load_modules(Path(tmp) / "missing"))

    def _fan_module(self, root, curve="Y"):
        module = root / "omnibook_fan_probe"
        params = module / "parameters"
        params.mkdir(parents=True)
        (params / "curve").write_text(curve + "\n")
        (params / "target").write_text("")
        (params / "active").write_text("N\n")
        return module, params

    def test_module_ready_never_loads_modules_without_cap_sys_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module, params = self._fan_module(root)
            with mock.patch.object(curve_control, "MODULE", module), \
                 mock.patch.object(curve_control, "PARAM", params), \
                 mock.patch.object(curve_control, "ensure_module") as ensure, \
                 mock.patch.object(curve_control, "can_load_modules", return_value=False):
                curve_control.module_ready()
                (params / "curve").write_text("N\n")
                with self.assertRaises(OSError):
                    curve_control.module_ready()
                ensure.assert_not_called()
            missing = root / "absent"
            with mock.patch.object(curve_control, "MODULE", missing), \
                 mock.patch.object(curve_control, "PARAM", missing / "parameters"), \
                 mock.patch.object(curve_control, "ensure_module") as ensure, \
                 mock.patch.object(curve_control, "can_load_modules", return_value=False):
                with self.assertRaises(OSError):
                    curve_control.module_ready()
                ensure.assert_not_called()
            with mock.patch.object(curve_control, "MODULE", missing), \
                 mock.patch.object(curve_control, "PARAM", missing / "parameters"), \
                 mock.patch.object(curve_control, "ensure_module") as ensure, \
                 mock.patch.object(curve_control, "can_load_modules", return_value=True):
                curve_control.module_ready()
                ensure.assert_called_once_with()

    def test_ensure_module_is_a_noop_when_loaded_and_locks_without_writable_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module, params = self._fan_module(root)
            base = root / "app"
            base.mkdir()
            base.chmod(0o555)
            try:
                with mock.patch.object(curve_control, "BASE", base), \
                     mock.patch.object(curve_control, "MODULE", module), \
                     mock.patch.object(curve_control, "PARAM", params), \
                     mock.patch.object(curve_control.subprocess, "run",
                                       side_effect=AssertionError("no insmod/rmmod")):
                    curve_control.ensure_module()
            finally:
                base.chmod(0o755)

    def test_sandbox_watch_detects_appearing_vanishing_and_recreated_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            present = root / "present"
            present.mkdir()
            later = root / "later"
            watch = curve_control.SandboxWatch((present, later), enabled=True)
            self.assertEqual(watch.changed(), [])
            later.mkdir()
            self.assertEqual(watch.changed(), [later])
            watch = curve_control.SandboxWatch((present, later), enabled=True)
            replacement = root / "replacement"
            replacement.mkdir()  # exists alongside the original: guaranteed new inode
            present.rmdir()
            replacement.rename(present)
            self.assertEqual(watch.changed(), [present])
            later.rmdir()
            self.assertEqual(watch.changed(), [present, later])
            self.assertEqual(curve_control.SandboxWatch((later,), enabled=False).changed(), [])
            later.mkdir()
            with mock.patch.dict(os.environ, {}, clear=True):
                idle = curve_control.SandboxWatch((root / "x",))
            (root / "x").mkdir()
            self.assertEqual(idle.changed(), [])
            with mock.patch.dict(os.environ, {"INVOCATION_ID": "abc"}):
                armed = curve_control.SandboxWatch((root / "y",))
            (root / "y").mkdir()
            self.assertEqual(armed.changed(), [root / "y"])

    def test_battery_driver_check_does_not_insmod_when_sandboxed(self):
        with tempfile.TemporaryDirectory() as tmp:
            param = Path(tmp) / "inhibit"
            with mock.patch.object(battery_limit, "PARAM", param), \
                 mock.patch.object(battery_limit, "driver_ready") as ready, \
                 mock.patch.object(battery_limit, "can_load_modules", return_value=False):
                with self.assertRaises(OSError):
                    battery_limit.driver_check()
                ready.assert_not_called()
                param.write_text("N\n")
                battery_limit.driver_check()
                ready.assert_not_called()
            with mock.patch.object(battery_limit, "PARAM", Path(tmp) / "missing"), \
                 mock.patch.object(battery_limit, "driver_ready") as ready, \
                 mock.patch.object(battery_limit, "can_load_modules", return_value=True):
                battery_limit.driver_check()
                ready.assert_called_once_with()

    def test_daemons_exit_for_restart_when_sandboxed_sysfs_changes(self):
        import signal
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            changed = mock.patch.object(curve_control.SandboxWatch, "changed",
                                        return_value=[root / "parameters"])
            with changed, \
                 mock.patch.object(curve_control, "STATUS", root / "fan-status.json"), \
                 mock.patch.object(curve_control, "firmware_control") as firmware, \
                 mock.patch.object(power_mode.PowerModeSync, "step",
                                   side_effect=AssertionError("loop body must not run")), \
                 mock.patch("sys.stderr"):
                with self.assertRaises(SystemExit) as raised:
                    curve_control.run()
                self.assertEqual(raised.exception.code, curve_control.SANDBOX_RELOAD_EXIT)
                firmware.assert_called()
            with mock.patch.object(battery_limit.SandboxWatch, "changed",
                                   return_value=[root / "parameters"]), \
                 mock.patch.object(battery_limit, "STATUS", root / "charge-status.json"), \
                 mock.patch.object(battery_limit, "release") as release, \
                 mock.patch.object(battery_limit, "load_settings",
                                   side_effect=AssertionError("loop body must not run")), \
                 mock.patch("sys.stderr"):
                with self.assertRaises(SystemExit) as raised:
                    battery_limit.run()
                self.assertEqual(raised.exception.code, curve_control.SANDBOX_RELOAD_EXIT)
                release.assert_called()


def _read_unit(path):
    sections = {}
    current = None
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, _, value = line.partition("=")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


class ServiceHardeningTests(unittest.TestCase):
    MINT = ROOT / "packaging" / "mint"
    NIXOS = ROOT / "packaging" / "nixos"
    COMMON = {
        "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
        "PrivateTmp": "yes", "PrivateDevices": "yes", "PrivateNetwork": "yes",
        "ProtectKernelTunables": "yes", "ProtectKernelLogs": "yes",
        "ProtectControlGroups": "yes", "ProtectClock": "yes", "LockPersonality": "yes",
        "RestrictNamespaces": "yes", "RestrictRealtime": "yes", "RestrictSUIDSGID": "yes",
        "RestrictAddressFamilies": "AF_UNIX", "SystemCallArchitectures": "native",
    }
    DAEMONS = {
        "omnibook-fan-curves.service": (
            "omnibook-fan-driver.service", "curve_control.py run",
            {"-/sys/module/omnibook_fan_probe/parameters",
             "-/sys/devices/platform/hp-wmi/platform-profile"}),
        "omnibook-charge-limit.service": (
            "omnibook-charge-driver.service", "battery_limit.py run",
            {"-/sys/module/omnibook_charge_control/parameters"}),
    }

    def _values(self, unit, section, key):
        return " ".join(unit.get(section, {}).get(key, [])).split()

    def _assert_common(self, unit, name):
        service = unit["Service"]
        for key, value in self.COMMON.items():
            self.assertEqual(service.get(key), [value], f"{name}: {key}")
        self.assertEqual(self._values(unit, "Service", "ReadOnlyPaths"), ["/sys"], name)

    def test_mint_daemons_are_unprivileged_and_sandboxed(self):
        for name, (driver, command, writable) in self.DAEMONS.items():
            unit = _read_unit(self.MINT / name)
            service = unit["Service"]
            self._assert_common(unit, name)
            self.assertEqual(service["CapabilityBoundingSet"], [""], name)
            self.assertEqual(service["ProtectKernelModules"], ["yes"], name)
            self.assertNotIn("ExecStartPre", service, name)
            self.assertNotIn("AmbientCapabilities", service, name)
            self.assertIn(command, service["ExecStart"][0])
            self.assertEqual(set(self._values(unit, "Service", "ReadWritePaths")), writable, name)
            self.assertEqual(self._values(unit, "Service", "SystemCallFilter"), ["@system-service"])
            self.assertIn(driver, self._values(unit, "Unit", "Wants"), name)
            self.assertIn(driver, self._values(unit, "Unit", "After"), name)
            self.assertEqual(service["Restart"], ["on-failure"], name)
            self.assertEqual(unit["Install"]["WantedBy"], ["multi-user.target"], name)

    def test_mint_driver_loaders_hold_only_cap_sys_module(self):
        for daemon, (name, _command, _writable) in self.DAEMONS.items():
            unit = _read_unit(self.MINT / name)
            service = unit["Service"]
            self._assert_common(unit, name)
            self.assertEqual(service["Type"], ["oneshot"], name)
            self.assertEqual(service["CapabilityBoundingSet"], ["CAP_SYS_MODULE"], name)
            self.assertNotIn("RemainAfterExit", service, name)
            self.assertNotIn("ReadWritePaths", service, name)
            self.assertNotIn("ProtectKernelModules", service, name)
            self.assertIn("load-driver", service["ExecStart"][0])
            self.assertIn(daemon, self._values(unit, "Unit", "Before"), name)
            self.assertIn("@module", self._values(unit, "Service", "SystemCallFilter"), name)
            self.assertNotIn("Install", unit, name)

    def test_mint_control_service_keeps_x11_vrr_path(self):
        unit = _read_unit(self.MINT / "omnibook-control.service")
        self.assertIn("-/etc/X11/xorg.conf.d", self._values(unit, "Service", "ReadWritePaths"))
        self.assertEqual(unit["Service"]["CapabilityBoundingSet"], [""])

    def test_nixos_module_hardening(self):
        text = (self.NIXOS / "module.nix").read_text()
        self.assertNotIn("ExecStartPre", text)
        self.assertNotIn('"-/etc/X11/xorg.conf.d"', text)
        for unit in ("omnibook-fan-driver", "omnibook-charge-driver"):
            self.assertIn(f"systemd.services.{unit} =", text)
        for expected in (
            'CapabilityBoundingSet = "CAP_SYS_MODULE";',
            'CapabilityBoundingSet = "";',
            "ProtectKernelModules = true;",
            'ProtectSystem = "strict";',
            "PrivateNetwork = true;",
            'RestrictAddressFamilies = "AF_UNIX";',
            'ReadOnlyPaths = [ "/sys" ];',
            '"-/sys/module/omnibook_fan_probe/parameters"',
            '"-/sys/devices/platform/hp-wmi/platform-profile"',
            '"-/sys/module/omnibook_charge_control/parameters"',
            'wants = [ "omnibook-fan-driver.service" ];',
            'wants = [ "omnibook-charge-driver.service" ];',
            'before = [ "omnibook-fan-curves.service" ];',
            'before = [ "omnibook-charge-limit.service" ];',
            "serviceConfig = daemonConfig // {",
            "config.services.power-profiles-daemon.package",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("RemainAfterExit =", text)
        nix = shutil.which("nix-instantiate")
        if nix:
            for name in ("module.nix", "package.nix"):
                result = subprocess.run([nix, "--parse", str(self.NIXOS / name)],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_installers_ship_driver_units(self):
        package = (self.NIXOS / "package.nix").read_text()
        install = (self.MINT / "install-system.sh").read_text()
        uninstall = (self.MINT / "uninstall.sh").read_text()
        live = (self.NIXOS / "install-live-battery-limit.sh").read_text()
        for unit in ("omnibook-fan-driver.service", "omnibook-charge-driver.service"):
            self.assertIn(f"../mint/{unit}", package)
            self.assertIn(unit, install)
            self.assertIn(unit, uninstall)
            self.assertIn(unit, live)
        self.assertIn("$units/$fan_driver $units/$charge_driver", install)
        self.assertIn("$units/$battery_driver $units/$fan_driver", live)
        for script in (self.MINT / "install-system.sh", self.MINT / "uninstall.sh",
                       self.NIXOS / "install-live-battery-limit.sh"):
            result = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_plasma_widget_display_controls_are_wired(self):
        qml = (self.NIXOS / "plasma" / "contents" / "ui" / "HpThermalControls.qml").read_text()
        package = (self.NIXOS / "package.nix").read_text()
        self.assertIn('"@DISPLAY_HELPER@"', qml)
        self.assertIn('--replace-fail @DISPLAY_HELPER@ "$app/display-vrr"', package)
        self.assertIn("KSCREEN_DOCTOR_FALLBACK = None", (ROOT / "app" / "display_vrr.py").read_text())
        self.assertIn("kdePackages.libkscreen}/bin/kscreen-doctor", package)
        for snippet in ('"vrr-policy " + modelData.key', '"rate " + modelData',
                        'key: "never"', 'key: "automatic"', 'key: "always"',
                        "root.displayStatusCommand", 'display.backend === "kscreen"'):
            self.assertIn(snippet, qml)

    def test_plasma_widget_quick_charge_and_fan_view_are_wired(self):
        qml = (self.NIXOS / "plasma" / "contents" / "ui" / "HpThermalControls.qml").read_text()
        for snippet in ('root.runRequest("hold-now", root.chargeHelper, true)',
                        'root.runRequest("set-enable 79 4", root.chargeHelper, true)',
                        'root.fanViewOverride = "hp"', 'root.fanViewOverride = "custom"',
                        'root.runRequest("curve auto")', "visible: root.showCustomCurves",
                        "visible: !root.showCustomCurves"):
            self.assertIn(snippet, qml)
        battery = control_runner.OPERATIONS["battery"]
        self.assertEqual(battery["hold-now"], 0)
        self.assertEqual(battery["set-enable"], 2)


class KdeBenchApuOnlyTests(unittest.TestCase):
    class NoBattery:
        def __truediv__(self, _name):
            raise AssertionError("BAT0 must not be read in --apu-only mode")

    def load_bench(self):
        import importlib.util
        path = ROOT / "tools" / "oled-power-bench" / "oled_gray_bench_kde.py"
        # The window class needs PySide6; the measurement code does not.
        qt = {"PySide6": mock.MagicMock(), "PySide6.QtCore": mock.MagicMock(),
              "PySide6.QtGui": mock.MagicMock(), "PySide6.QtWidgets": mock.MagicMock(QWidget=object)}
        with mock.patch.dict(sys.modules, qt):
            spec = importlib.util.spec_from_file_location("oled_gray_bench_kde", path)
            bench = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bench)
        return bench

    def test_apu_window_reports_apu_watts_without_battery(self):
        import threading
        bench = self.load_bench()
        with tempfile.TemporaryDirectory() as tmp:
            ppt = Path(tmp) / "power1_average"
            ppt.write_text("7250000\n")
            backlight = Path(tmp) / "backlight"
            backlight.mkdir()
            (backlight / "brightness").write_text("200\n")
            (backlight / "max_brightness").write_text("400\n")
            ticks = iter(i * 0.25 for i in range(100))
            with mock.patch.object(bench, "BAT_DIR", self.NoBattery()), \
                    mock.patch.object(bench, "BL_DIR", backlight):
                row = bench.measure_apu_window(2.0, ppt, None, threading.Event(),
                                               clock=lambda: next(ticks), sleep=lambda _s: None)
        self.assertEqual(row["apu_ppt_w"], 7.25)
        self.assertEqual(row["apu_samples"], 4)
        self.assertEqual(row["dt_s"], 2.0)
        self.assertEqual(row["bl_min_pct"], 50.0)
        self.assertIsNone(row["fan_rpm_mean"])
        self.assertNotIn("total_w", row)

    def test_apu_only_without_amdgpu_power_exits_before_battery_or_display(self):
        bench = self.load_bench()
        with mock.patch.object(sys, "argv", ["bench", "--apu-only"]), \
                mock.patch.object(bench, "BAT_DIR", self.NoBattery()), \
                mock.patch.object(bench, "find_amdgpu_ppt_path", return_value=None), \
                mock.patch.object(bench, "query_kscreen") as kscreen, \
                mock.patch("builtins.print"):
            self.assertEqual(bench.main(), 2)
        kscreen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
