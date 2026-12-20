"""Inspect and toggle X11/Cinnamon OLED refresh rate and Forced VRR."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

from curve_control import atomic_write

XORG_CONF_DIR = Path("/etc/X11/xorg.conf.d")
XORG_VRR_CONF = XORG_CONF_DIR / "20-amdgpu-vrr.conf"
XORG_VRR_ID = 'Identifier "AMDgpu-VRR"'
XORG_VRR_CONTENT = (
    'Section "OutputClass"\n'
    '    Identifier "AMDgpu-VRR"\n'
    '    MatchDriver "amdgpu"\n'
    '    Driver "amdgpu"\n'
    '    Option "VariableRefresh" "true"\n'
    'EndSection\n'
)
XORG_LOGS = (
    Path("/var/log/Xorg.0.log"),
    Path.home() / ".local/share/xorg/Xorg.0.log",
)
DRIRC_APPS = ("cinnamon", "muffin")
HWMON_ROOT = Path("/sys/class/hwmon")


def drirc_path():
    return Path.home() / ".drirc"


def read_apu_watts(hwmon_root=HWMON_ROOT):
    try:
        devices = sorted(hwmon_root.glob("hwmon*"))
    except OSError:
        return None
    for device in devices:
        try:
            if (device / "name").read_text().strip() != "amdgpu":
                continue
            for filename in ("power1_average", "power1_input"):
                path = device / filename
                if path.is_file():
                    microwatts = int(path.read_text().strip())
                    if microwatts >= 0:
                        return round(microwatts / 1_000_000, 1)
        except (OSError, ValueError):
            continue
    return None


def parse_xrandr_props(text):
    """Parse connected eDP output, active mode/rate, available rates, and vrr_capable."""
    output = None
    in_edp = False
    vrr_capable = False
    current_mode = None
    current_rate = None
    modes = {}
    output_re = re.compile(r"^(\S+)\s+(connected|disconnected)\b")
    mode_re = re.compile(r"^\s+(\d+x\d+)\s+(.+)$")
    rate_re = re.compile(r"(\d+(?:\.\d+)?)([*+ ]*)")

    for line in text.splitlines():
        match = output_re.match(line)
        if match:
            name, state = match.groups()
            if in_edp:
                break
            if state == "connected" and name.lower().startswith("edp"):
                output = name
                in_edp = True
            continue
        if not in_edp:
            continue
        stripped = line.strip()
        if stripped.startswith("vrr_capable:"):
            vrr_capable = stripped.split(":", 1)[1].strip() == "1"
            continue
        mode_match = mode_re.match(line)
        if mode_match:
            res, rest = mode_match.groups()
            rate_map = modes.setdefault(res, {})
            for rate_str, flags in rate_re.findall(rest):
                rounded = round(float(rate_str))
                if rounded <= 0:
                    continue
                if rounded not in rate_map or "*" in flags:
                    rate_map[rounded] = rate_str
                if "*" in flags:
                    current_mode = res
                    current_rate = rounded

    if not output or not current_mode:
        return None
    available_rates = sorted(modes.get(current_mode, {}).keys())
    return {
        "output": output,
        "mode": current_mode,
        "rate": current_rate,
        "rates": available_rates,
        "rate_strings": {str(k): v for k, v in modes.get(current_mode, {}).items()},
        "vrr_capable": vrr_capable,
    }


def query_xrandr():
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and not os.environ.get("DISPLAY"):
        return None
    xrandr = shutil.which("xrandr")
    if not xrandr:
        return None
    try:
        result = subprocess.run([xrandr, "--props"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_xrandr_props(result.stdout)


def read_xorg_vrr(conf_path=XORG_VRR_CONF):
    try:
        text = conf_path.read_text()
    except OSError:
        return False, False
    enabled = bool(re.search(r'Option\s+"VariableRefresh"\s+"(?:true|on|1)"', text, re.IGNORECASE))
    tearfree_false = bool(re.search(r'Option\s+"TearFree"\s+"(?:false|off|0)"', text, re.IGNORECASE))
    return enabled, tearfree_false


def read_drirc_vrr(path=None):
    target = drirc_path() if path is None else Path(path)
    try:
        root = ET.fromstring(target.read_text())
    except (OSError, ET.ParseError):
        return False
    enabled_apps = set()
    for app in root.findall(".//application"):
        exe = app.attrib.get("executable") or app.attrib.get("name")
        if exe not in DRIRC_APPS:
            continue
        for option in app.findall("option"):
            if (option.attrib.get("name") == "adaptive_sync"
                    and option.attrib.get("value", "").lower() == "true"):
                enabled_apps.add(exe)
    return all(name in enabled_apps for name in DRIRC_APPS)


def update_drirc(enable, path=None):
    target = drirc_path() if path is None else Path(path)
    if target.is_file():
        try:
            root = ET.fromstring(target.read_text())
        except ET.ParseError as error:
            raise ValueError(f"Could not parse {target}: {error}") from error
        if root.tag != "driconf":
            raise ValueError(f"Unexpected root element in {target}: {root.tag}")
    elif enable:
        root = ET.Element("driconf")
    else:
        return

    devices = root.findall("device")
    if enable:
        device = devices[0] if devices else ET.SubElement(root, "device")
        for app_name in DRIRC_APPS:
            app = None
            for existing in device.findall("application"):
                if (existing.attrib.get("executable") == app_name
                        or existing.attrib.get("name") == app_name):
                    app = existing
                    break
            if app is None:
                app = ET.SubElement(device, "application", name=app_name, executable=app_name)
            opt = None
            for existing_opt in app.findall("option"):
                if existing_opt.attrib.get("name") == "adaptive_sync":
                    opt = existing_opt
                    break
            if opt is None:
                opt = ET.SubElement(app, "option", name="adaptive_sync", value="true")
            else:
                opt.attrib["value"] = "true"
        ET.indent(root, space="  ")
        atomic_write(target, ET.tostring(root, encoding="unicode") + "\n")
    else:
        for device in list(devices):
            for app in list(device.findall("application")):
                exe = app.attrib.get("executable") or app.attrib.get("name")
                if exe not in DRIRC_APPS:
                    continue
                for opt in list(app.findall("option")):
                    if opt.attrib.get("name") == "adaptive_sync":
                        app.remove(opt)
                if len(app) == 0:
                    device.remove(app)
            if len(device) == 0 and not device.attrib:
                root.remove(device)
        if len(root) == 0:
            target.unlink(missing_ok=True)
        else:
            ET.indent(root, space="  ")
            atomic_write(target, ET.tostring(root, encoding="unicode") + "\n")


def read_xorg_session_vrr(log_paths=XORG_LOGS):
    for path in log_paths:
        try:
            text = Path(path).read_text(errors="replace")
        except OSError:
            continue
        state = None
        for line in text.splitlines():
            if "VariableRefresh:" in line:
                lower = line.lower()
                if "enabled" in lower:
                    state = True
                elif "disabled" in lower:
                    state = False
        if state is not None:
            return state
    return False


def write_xorg_vrr_config(enable, conf_path=XORG_VRR_CONF):
    target = Path(conf_path)
    if enable:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, XORG_VRR_CONTENT)
    elif target.exists():
        if target.is_symlink() or not target.is_file():
            raise OSError(f"Refusing to remove non-regular file: {target}")
        if XORG_VRR_ID not in target.read_text(errors="replace"):
            raise OSError(f"Refusing to remove unmanaged Xorg config: {target}")
        target.unlink()


def display_decision(state):
    if not state.get("available"):
        return "X11 eDP display controls unavailable."
    rate = state.get("rate")
    rates = state.get("rates") or []
    min_rate = min(rates) if rates else 48
    max_rate = max(rates) if rates else 120
    configured = bool(state.get("vrr_configured"))
    session = bool(state.get("vrr_session_enabled"))
    if configured and not session:
        return "Forced VRR enabled. Sign out and back in to activate."
    if not configured and session:
        return "Forced VRR disabled. Sign out and back in to apply."
    if configured and session:
        if state.get("tearfree_false"):
            return "Forced VRR active (legacy TearFree=false config; toggle VRR to refresh)."
        if rate is not None and rate < max_rate:
            return f"Fixed {rate} Hz. Switch to {max_rate} Hz for {min_rate}–{max_rate} Hz VRR."
        return f"Forced VRR active ({min_rate}–{max_rate} Hz)."
    if rate is not None and rate <= min_rate and min_rate < max_rate:
        return f"Fixed {rate} Hz battery saver (VRR off)."
    if rate is not None:
        return f"Fixed {rate} Hz (VRR off)."
    return "Display refresh rate active."


def display_summary(state):
    if not state.get("available"):
        return "Display unavailable"
    parts = [state["mode"]]
    if state.get("rate") is not None:
        parts.append(f'{state["rate"]} Hz')
    if state.get("apu_watts") is not None:
        parts.append(f'APU {state["apu_watts"]:.1f} W')
    return " · ".join(parts)


def status(xrandr_info=None, conf_path=XORG_VRR_CONF, drirc=None,
           log_paths=XORG_LOGS, hwmon_root=HWMON_ROOT):
    info = query_xrandr() if xrandr_info is None else xrandr_info
    xorg_vrr, tearfree_false = read_xorg_vrr(conf_path)
    drirc_vrr = read_drirc_vrr(drirc)
    vrr_configured = xorg_vrr and drirc_vrr
    vrr_session_enabled = read_xorg_session_vrr(log_paths)
    apu_watts = read_apu_watts(hwmon_root)
    if not info:
        result = {
            "available": False,
            "xorg_vrr": xorg_vrr,
            "drirc_vrr": drirc_vrr,
            "vrr_configured": vrr_configured,
            "vrr_session_enabled": vrr_session_enabled,
            "relogin_required": vrr_configured != vrr_session_enabled,
            "tearfree_false": tearfree_false,
            "apu_watts": apu_watts,
        }
        result["summary"] = display_summary(result)
        result["decision"] = display_decision(result)
        return result

    result = {
        "available": True,
        "output": info["output"],
        "mode": info["mode"],
        "rate": info["rate"],
        "rates": info["rates"],
        "vrr_capable": info["vrr_capable"],
        "xorg_vrr": xorg_vrr,
        "drirc_vrr": drirc_vrr,
        "vrr_configured": vrr_configured,
        "vrr_session_enabled": vrr_session_enabled,
        "relogin_required": vrr_configured != vrr_session_enabled,
        "tearfree_false": tearfree_false,
        "apu_watts": apu_watts,
    }
    result["summary"] = display_summary(result)
    result["decision"] = display_decision(result)
    return result


def set_rate(rate_arg):
    try:
        requested = int(rate_arg)
    except ValueError as error:
        raise ValueError("Refresh rate must be a whole number in Hz.") from error
    info = query_xrandr()
    if not info:
        raise OSError("No active X11 eDP display found.")
    rate_str = info["rate_strings"].get(str(requested))
    if not rate_str:
        choices = ", ".join(str(r) for r in info["rates"])
        raise ValueError(f"Unsupported refresh rate {requested} Hz (available: {choices}).")
    xrandr = shutil.which("xrandr")
    if not xrandr:
        raise OSError("xrandr is not installed.")
    result = subprocess.run(
        [xrandr, "--output", info["output"], "--mode", info["mode"], "--rate", rate_str],
        capture_output=True, text=True, timeout=5,
    )
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or f"Failed to switch refresh rate to {requested} Hz.")


def set_rate_max(xrandr_info=None, runner=None):
    info = query_xrandr() if xrandr_info is None else xrandr_info
    if not info or not info.get("rates"):
        return False
    max_rate = max(info["rates"])
    if info.get("rate") == max_rate:
        return False
    if runner is not None:
        runner(str(max_rate))
    else:
        set_rate(str(max_rate))
    return True


def main(args):
    if args == ["status"]:
        print(json.dumps(status()))
        return
    if args == ["rate-max"]:
        set_rate_max()
        return
    if len(args) == 2 and args[0] == "rate":
        set_rate(args[1])
        return
    if args in (["vrr-enable"], ["vrr-disable"]):
        enable = args == ["vrr-enable"]
        if os.geteuid() != 0:
            from control_runner import request
            request("display", args)
            update_drirc(enable)
        else:
            write_xorg_vrr_config(enable)
        return
    raise ValueError("Use status, rate HZ, rate-max, vrr-enable, or vrr-disable.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
