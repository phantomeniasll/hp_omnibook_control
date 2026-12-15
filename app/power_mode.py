"""Manage AC/Battery Power Mode presets using power-profiles-daemon and HP Thermal Mode."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from battery_limit import ac_online_path
from curve_control import STATE, atomic_write, read_hp_mode, switch_hp_mode

CONFIG = STATE / "power-mode.json"
PROFILES = ("power-saver", "balanced", "performance")
LABELS = {
    "power-saver": "Power Saver",
    "balanced": "Balanced",
    "performance": "Performance",
}
HP_MODE_MAP = {
    "power-saver": "quiet",
    "balanced": "balanced",
    "performance": "performance",
}
DEFAULT_BATTERY = "power-saver"
DEFAULT_AC = "balanced"


def check_profile(profile):
    if profile not in PROFILES:
        raise ValueError("Power mode must be power-saver, balanced, or performance.")
    return profile


def load_settings(config_path=None):
    target = CONFIG if config_path is None else Path(config_path)
    try:
        data = json.loads(target.read_text())
    except FileNotFoundError:
        return {"battery": DEFAULT_BATTERY, "ac": DEFAULT_AC}
    if not isinstance(data, dict):
        raise ValueError("Invalid power mode settings.")
    return {
        "battery": check_profile(data.get("battery", DEFAULT_BATTERY)),
        "ac": check_profile(data.get("ac", DEFAULT_AC)),
    }


def save_settings(which, profile, config_path=None):
    if which not in ("battery", "ac"):
        raise ValueError("Target must be battery or ac.")
    check_profile(profile)
    target = CONFIG if config_path is None else Path(config_path)
    if not target.parent.is_dir():
        raise OSError("Install the background fan service first.")
    with target.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            settings = load_settings(target)
        except ValueError:
            settings = {"battery": DEFAULT_BATTERY, "ac": DEFAULT_AC}
        settings[which] = profile
        atomic_write(target, json.dumps(settings, indent=2) + "\n")
    return settings


def read_ac_online():
    try:
        return ac_online_path().read_text().strip() == "1"
    except OSError:
        return None


def read_current_profile():
    ppd = shutil.which("powerprofilesctl")
    if not ppd:
        return None
    try:
        result = subprocess.run([ppd, "get"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value if value in PROFILES else None


def set_system_profile(profile):
    check_profile(profile)
    ppd = shutil.which("powerprofilesctl")
    if not ppd:
        raise OSError("powerprofilesctl is not installed.")
    result = subprocess.run([ppd, "set", profile], capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or f"Could not set power profile to {profile}.")


def sync_hp_mode_for_profile(profile):
    hp_target = HP_MODE_MAP.get(profile)
    if not hp_target:
        return
    try:
        switch_hp_mode(hp_target)
    except OSError:
        pass


def apply_profile(profile, include_system=True, include_hp=True):
    check_profile(profile)
    if include_system:
        set_system_profile(profile)
    if include_hp:
        sync_hp_mode_for_profile(profile)


def desired_profile(online, settings):
    if online is True:
        return settings["ac"]
    if online is False:
        return settings["battery"]
    return None


def config_signature(config_path=None):
    target = CONFIG if config_path is None else Path(config_path)
    try:
        stat = target.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


class PowerModeSync:
    """Apply power-profiles-daemon + HP thermal mode on AC/Battery or config changes."""

    def __init__(self, config_path=None):
        self.config_path = config_path
        self.last_online = None
        self.last_sig = object()

    def step(self, online=None):
        if online is None:
            online = read_ac_online()
        if online is None:
            return None
        sig = config_signature(self.config_path)
        if online == self.last_online and sig == self.last_sig:
            return None
        try:
            settings = load_settings(self.config_path)
        except (OSError, ValueError):
            settings = {"battery": DEFAULT_BATTERY, "ac": DEFAULT_AC}
        target = desired_profile(online, settings)
        self.last_online = online
        self.last_sig = sig
        if target:
            try:
                set_system_profile(target)
            except (OSError, ValueError):
                pass
            sync_hp_mode_for_profile(target)
        return target


def status(config_path=None):
    current = read_current_profile()
    online = read_ac_online()
    try:
        settings = load_settings(config_path)
    except (OSError, ValueError):
        settings = {"battery": DEFAULT_BATTERY, "ac": DEFAULT_AC}
    hp_mode, _choices = read_hp_mode()
    available = current is not None
    state_label = "Plugged in" if online is True else ("On Battery" if online is False else "Power")
    current_label = LABELS.get(current, "Unavailable")
    parts = [state_label, current_label]
    if hp_mode:
        parts.append(f"HP {hp_mode.capitalize()}")
    return {
        "available": available,
        "current": current,
        "online": online,
        "battery": settings["battery"],
        "ac": settings["ac"],
        "hp_mode": hp_mode,
        "summary": " · ".join(parts),
        "decision": "Switches Power Profile & HP Thermal Mode on AC/Battery; restores 120 Hz when plugged in.",
    }


def main(args):
    if args == ["status"]:
        print(json.dumps(status()))
        return
    if len(args) == 2 and args[0] in ("set-battery", "set-ac"):
        which = "battery" if args[0] == "set-battery" else "ac"
        profile = check_profile(args[1])
        if os.geteuid() != 0:
            from control_runner import request
            request("power", args)
            online = read_ac_online()
            if (which == "ac" and online is True) or (which == "battery" and online is False):
                set_system_profile(profile)
        else:
            save_settings(which, profile)
            online = read_ac_online()
            if (which == "ac" and online is True) or (which == "battery" and online is False):
                sync_hp_mode_for_profile(profile)
        return
    raise ValueError("Use status, set-battery PROFILE, or set-ac PROFILE.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
