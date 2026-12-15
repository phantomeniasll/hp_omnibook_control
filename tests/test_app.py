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
        self.assertEqual(curve_control.check_profiles(profiles), profiles)

    def test_check_profiles_rejects_invalid_inputs(self):
        cases = [
            {"quiet": [[60, 3150], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3150]]},
            {**self._valid_profiles(), "quiet": [[60, 3150], [60, 3200]]},
            {**self._valid_profiles(), "quiet": [[29, 3150], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3150], [83, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3125], [80, 4200]]},
            {**self._valid_profiles(), "quiet": [[60, 3500], [80, 3400]]},
            {**self._valid_profiles(), "quiet": [[True, 3150], [80, 4200]]},
        ]
        for bad in cases:
            with self.assertRaises(ValueError):
                curve_control.check_profiles(bad)

    def test_curve_rpm_interpolation_and_bounds(self):
        points = [[50, 3000], [60, 3500], [70, 4500]]
        self.assertEqual(curve_control.curve_rpm(points, 49.9), 0)
        self.assertEqual(curve_control.curve_rpm(points, 50), 3000)
        self.assertEqual(curve_control.curve_rpm(points, 55), 3250)
        self.assertEqual(curve_control.curve_rpm(points, 65), 4000)
        self.assertEqual(curve_control.curve_rpm(points, 90), 4500)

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
            with mock.patch.object(display_vrr, "query_xrandr", return_value=None):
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


if __name__ == "__main__":
    unittest.main()
