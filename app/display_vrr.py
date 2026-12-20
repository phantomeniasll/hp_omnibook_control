"""Inspect and switch the OLED refresh rate and VRR / Adaptive Sync.

Two backends are supported:

* ``kscreen`` (KDE Plasma on Wayland): refresh rate and Adaptive Sync policy
  are applied instantly through ``kscreen-doctor`` as the session user.
* ``x11`` (Cinnamon/Mint and other X11 sessions): ``xrandr`` switches the
  refresh rate; Forced VRR is an Xorg ``OutputClass`` snippet (written by the
  root control service) plus a per-user ``~/.drirc`` and needs a re-login.
"""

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
NIXOS_MARKER = Path("/etc/NIXOS")
OS_RELEASE = Path("/etc/os-release")
NIXOS_X11_VRR_HINT = (
    "On NixOS, /etc is declarative: enable Forced VRR with "
    "services.xserver.deviceSection = ''Option \"VariableRefresh\" \"true\"'';"
)

BACKENDS = ("kscreen", "x11")
# Index = KScreen::Output::VrrPolicy (vrrPolicy in `kscreen-doctor -j`).
KSCREEN_VRR_POLICIES = ("never", "always", "automatic")
# Order shown in the UIs: Off / Auto / Always.
VRR_POLICIES = ("never", "automatic", "always")
VRR_POLICY_LABELS = {"never": "Off", "automatic": "Auto", "always": "Always"}
VRR_POLICY_ALIASES = {"off": "never", "auto": "automatic", "on": "always"}
# package.nix substitutes the packaged kscreen-doctor here as a PATH fallback.
KSCREEN_DOCTOR_FALLBACK = None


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
    # XWayland only emulates RandR (it even mirrors the eDP-1 name): switching
    # modes there never reaches the real panel, so X11 controls are X11-only.
    if session_is_wayland() and os.environ.get("OMNIBOOK_DISPLAY_BACKEND", "").lower() != "x11":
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


def is_nixos():
    if NIXOS_MARKER.exists():
        return True
    try:
        lines = OS_RELEASE.read_text().splitlines()
    except OSError:
        return False
    return any(line.strip() in ("ID=nixos", 'ID="nixos"') for line in lines)


def session_is_wayland(env=None):
    env = os.environ if env is None else env
    session = env.get("XDG_SESSION_TYPE", "").strip().lower()
    if session == "wayland":
        return True
    if session:
        return False
    return bool(env.get("WAYLAND_DISPLAY"))


def kscreen_doctor():
    found = shutil.which("kscreen-doctor")
    if found:
        return found
    if KSCREEN_DOCTOR_FALLBACK and os.access(KSCREEN_DOCTOR_FALLBACK, os.X_OK):
        return KSCREEN_DOCTOR_FALLBACK
    return None


def detect_backend(env=None):
    """Pick ``kscreen`` on Wayland sessions with kscreen-doctor, else ``x11``."""
    env = os.environ if env is None else env
    forced = env.get("OMNIBOOK_DISPLAY_BACKEND", "").strip().lower()
    if forced in BACKENDS:
        return forced
    if session_is_wayland(env) and kscreen_doctor():
        return "kscreen"
    return "x11"


def _kscreen_mode(raw):
    if not isinstance(raw, dict):
        return None
    mode_id = raw.get("id")
    size = raw.get("size")
    try:
        rate = float(raw.get("refreshRate"))
        width, height = int(size["width"]), int(size["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if mode_id is None or isinstance(mode_id, bool) or rate <= 0 or width <= 0 or height <= 0:
        return None
    return {"id": str(mode_id), "rate": rate, "size": (width, height)}


def pick_kscreen_mode(modes, hz, preferred=()):
    """Choose the mode for ``hz``: preferred modes first, then closest refresh."""
    bucket = [mode for mode in modes if round(mode["rate"]) == hz]
    if not bucket:
        return None
    for preferred_id in preferred:
        for mode in bucket:
            if mode["id"] == preferred_id:
                return mode
    return min(bucket, key=lambda mode: (abs(mode["rate"] - hz), mode["id"]))


def parse_kscreen_json(data):
    """Parse `kscreen-doctor -j` output for the connected, enabled eDP panel."""
    if isinstance(data, (str, bytes, bytearray)):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        return None
    for output in outputs:
        if not isinstance(output, dict):
            continue
        name = output.get("name")
        if not isinstance(name, str) or not name.lower().startswith("edp"):
            continue
        if output.get("connected") is not True or output.get("enabled") is not True:
            continue
        modes = [mode for mode in map(_kscreen_mode, output.get("modes") or []) if mode]
        current_id = str(output.get("currentModeId"))
        current = next((mode for mode in modes if mode["id"] == current_id), None)
        if current is None:
            continue
        preferred = [str(mode_id) for mode_id in output.get("preferredModes") or []]
        same_size = [mode for mode in modes if mode["size"] == current["size"]]
        mode_ids = {}
        for hz in sorted({round(mode["rate"]) for mode in same_size}):
            if hz > 0:
                mode_ids[str(hz)] = pick_kscreen_mode(same_size, hz, preferred)["id"]
        policy_index = output.get("vrrPolicy")
        policy = None
        if type(policy_index) is int and 0 <= policy_index < len(KSCREEN_VRR_POLICIES):
            policy = KSCREEN_VRR_POLICIES[policy_index]
        output_id = output.get("id")
        return {
            "output": name,
            "output_id": None if output_id is None else str(output_id),
            "mode": "{}x{}".format(*current["size"]),
            "rate": round(current["rate"]),
            "rates": sorted(int(hz) for hz in mode_ids),
            "mode_ids": mode_ids,
            "current_mode_id": current_id,
            "vrr_policy": policy,
            "vrr_capable": policy is not None,
        }
    return None


def parse_kscreen_vrr_capability(text, output_name):
    """Read `kscreen-doctor -o`; returns False for "Vrr: incapable", None if unknown."""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text or "")
    current = None
    for line in clean.splitlines():
        header = re.match(r"^Output:\s+\S+\s+(\S+)", line)
        if header:
            current = header.group(1)
            continue
        if current == output_name:
            match = re.match(r"^\s*Vrr:\s*(.+?)\s*$", line)
            if match:
                return match.group(1).lower() != "incapable"
    return None


def _run_kscreen(args, timeout=5):
    tool = kscreen_doctor()
    if not tool:
        return None
    # libkscreen picks its backend from the Qt platform: an inherited
    # QT_QPA_PLATFORM=xcb/offscreen would query XWayland or a fake screen.
    env = {**os.environ, "QT_QPA_PLATFORM": "wayland"}
    try:
        return subprocess.run([tool, *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def query_kscreen():
    result = _run_kscreen(["-j"])
    if result is None or result.returncode != 0:
        return None
    info = parse_kscreen_json(result.stdout)
    if info is None:
        return None
    if info["vrr_policy"] is not None:
        outputs = _run_kscreen(["-o"])
        if outputs is not None and outputs.returncode == 0:
            capable = parse_kscreen_vrr_capability(outputs.stdout, info["output"])
            if capable is not None:
                info["vrr_capable"] = capable
    return info


def apply_kscreen(info, setting):
    """Run `kscreen-doctor output.<name>.<setting>` for the panel in ``info``."""
    target = info["output"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", target):
        target = info.get("output_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", target):
        raise OSError(f"Unsupported display output name: {info['output']}")
    result = _run_kscreen([f"output.{target}.{setting}"], timeout=10)
    if result is None:
        raise OSError("kscreen-doctor is not installed.")
    # kscreen-doctor exits 0 even for unknown outputs or values: callers
    # re-query and verify the change instead of trusting the exit status.
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or f"kscreen-doctor could not apply {setting}.")
    return (result.stderr or result.stdout or "").strip()


def set_kscreen_rate(requested, info=None, query=None):
    query = query_kscreen if query is None else query
    info = query() if info is None else info
    if not info:
        raise OSError("No active KScreen eDP display found.")
    if requested == info["rate"]:
        return False
    mode_id = info["mode_ids"].get(str(requested))
    if not mode_id:
        choices = ", ".join(str(rate) for rate in info["rates"])
        raise ValueError(f"Unsupported refresh rate {requested} Hz (available: {choices}).")
    detail = apply_kscreen(info, f"mode.{mode_id}")
    updated = query()
    if not updated or updated["rate"] != requested:
        raise OSError(detail or f"KScreen did not switch {info['output']} to {requested} Hz.")
    return True


def normalize_vrr_policy(policy):
    value = str(policy).strip().lower()
    value = VRR_POLICY_ALIASES.get(value, value)
    if value not in VRR_POLICIES:
        raise ValueError("Adaptive Sync policy must be never, automatic, or always.")
    return value


def set_kscreen_vrr_policy(policy, info=None, query=None):
    policy = normalize_vrr_policy(policy)
    query = query_kscreen if query is None else query
    info = query() if info is None else info
    if not info:
        raise OSError("No active KScreen eDP display found.")
    if info.get("vrr_policy") == policy:
        return False
    if not info.get("vrr_capable"):
        raise OSError("This display does not support Adaptive Sync.")
    detail = apply_kscreen(info, f"vrrpolicy.{policy}")
    updated = query()
    if not updated or updated.get("vrr_policy") != policy:
        raise OSError(detail or f"KScreen did not apply the {policy} Adaptive Sync policy.")
    return True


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


def kscreen_decision(state):
    rate = state.get("rate")
    rates = state.get("rates") or []
    min_rate = min(rates) if rates else 48
    max_rate = max(rates) if rates else 120
    policy = state.get("vrr_policy")
    if policy is None or not state.get("vrr_capable"):
        if rate is not None:
            return f"Fixed {rate} Hz (display does not report Adaptive Sync)."
        return "Display refresh rate active."
    if policy == "never":
        if rate is not None and rate <= min_rate and min_rate < max_rate:
            return f"Fixed {rate} Hz battery saver (Adaptive Sync off)."
        return f"Fixed {rate} Hz (Adaptive Sync off)."
    if rate is not None and rate < max_rate:
        return f"Fixed {rate} Hz mode. Switch to {max_rate} Hz for {min_rate}–{max_rate} Hz Adaptive Sync."
    if policy == "automatic":
        return f"Adaptive Sync automatic ({min_rate}–{max_rate} Hz for fullscreen apps)."
    return f"Adaptive Sync always on ({min_rate}–{max_rate} Hz)."


def display_decision(state):
    if state.get("backend") == "kscreen":
        if not state.get("available"):
            return "KScreen eDP display controls unavailable."
        return kscreen_decision(state)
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
    if state.get("backend") == "kscreen" and state.get("vrr_capable") \
            and state.get("vrr_policy") in VRR_POLICY_LABELS:
        parts.append(f'VRR {VRR_POLICY_LABELS[state["vrr_policy"]]}')
    if state.get("apu_watts") is not None:
        parts.append(f'APU {state["apu_watts"]:.1f} W')
    return " · ".join(parts)


def kscreen_status(info, hwmon_root=HWMON_ROOT):
    apu_watts = read_apu_watts(hwmon_root)
    if not info:
        result = {
            "available": False,
            "backend": "kscreen",
            "vrr_policy": None,
            "vrr_policies": [],
            "xorg_vrr": False,
            "drirc_vrr": False,
            "vrr_configured": False,
            "vrr_session_enabled": False,
            "relogin_required": False,
            "tearfree_false": False,
            "vrr_toggle": False,
            "apu_watts": apu_watts,
        }
    else:
        policy = info.get("vrr_policy")
        capable = bool(info.get("vrr_capable"))
        enabled = capable and policy in ("automatic", "always")
        result = {
            "available": True,
            "backend": "kscreen",
            "output": info["output"],
            "mode": info["mode"],
            "rate": info["rate"],
            "rates": info["rates"],
            "vrr_capable": capable,
            "vrr_policy": policy,
            "vrr_policies": list(VRR_POLICIES) if capable else [],
            "xorg_vrr": False,
            "drirc_vrr": False,
            # KScreen applies the policy instantly: configured == active.
            "vrr_configured": enabled,
            "vrr_session_enabled": enabled,
            "relogin_required": False,
            "tearfree_false": False,
            "vrr_toggle": capable,
            "apu_watts": apu_watts,
        }
    result["summary"] = display_summary(result)
    result["decision"] = display_decision(result)
    return result


def x11_status(info, conf_path=XORG_VRR_CONF, drirc=None, log_paths=XORG_LOGS,
               hwmon_root=HWMON_ROOT):
    xorg_vrr, tearfree_false = read_xorg_vrr(conf_path)
    drirc_vrr = read_drirc_vrr(drirc)
    vrr_configured = xorg_vrr and drirc_vrr
    vrr_session_enabled = read_xorg_session_vrr(log_paths)
    apu_watts = read_apu_watts(hwmon_root)
    common = {
        "backend": "x11",
        "vrr_policy": None,
        "vrr_policies": [],
        "xorg_vrr": xorg_vrr,
        "drirc_vrr": drirc_vrr,
        "vrr_configured": vrr_configured,
        "vrr_session_enabled": vrr_session_enabled,
        "relogin_required": vrr_configured != vrr_session_enabled,
        "tearfree_false": tearfree_false,
        # NixOS manages /etc declaratively; the root service cannot toggle it.
        "vrr_toggle": not is_nixos(),
        "apu_watts": apu_watts,
    }
    if not info:
        result = {"available": False, **common}
    else:
        result = {
            "available": True,
            "output": info["output"],
            "mode": info["mode"],
            "rate": info["rate"],
            "rates": info["rates"],
            "vrr_capable": info["vrr_capable"],
            **common,
        }
    result["summary"] = display_summary(result)
    result["decision"] = display_decision(result)
    return result


def status(xrandr_info=None, conf_path=XORG_VRR_CONF, drirc=None,
           log_paths=XORG_LOGS, hwmon_root=HWMON_ROOT, kscreen_info=None, backend=None):
    if xrandr_info is not None:
        backend = "x11"
    elif kscreen_info is not None:
        backend = "kscreen"
    elif backend is None:
        backend = detect_backend()
    if backend == "kscreen":
        info = query_kscreen() if kscreen_info is None else kscreen_info
        return kscreen_status(info, hwmon_root)
    info = query_xrandr() if xrandr_info is None else xrandr_info
    return x11_status(info, conf_path, drirc, log_paths, hwmon_root)


def parse_rate(rate_arg):
    try:
        return int(rate_arg)
    except (TypeError, ValueError) as error:
        raise ValueError("Refresh rate must be a whole number in Hz.") from error


def set_x11_rate(requested):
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


def set_rate(rate_arg, backend=None):
    requested = parse_rate(rate_arg)
    backend = detect_backend() if backend is None else backend
    if backend == "kscreen":
        set_kscreen_rate(requested)
    else:
        set_x11_rate(requested)


def set_rate_max(xrandr_info=None, runner=None, kscreen_info=None, backend=None):
    if xrandr_info is not None:
        backend, info = "x11", xrandr_info
    elif kscreen_info is not None:
        backend, info = "kscreen", kscreen_info
    else:
        backend = detect_backend() if backend is None else backend
        info = query_kscreen() if backend == "kscreen" else query_xrandr()
    if not info or not info.get("rates"):
        return False
    max_rate = max(info["rates"])
    if info.get("rate") == max_rate:
        return False
    if runner is not None:
        runner(str(max_rate))
    elif backend == "kscreen":
        set_kscreen_rate(max_rate, info)
    else:
        set_rate(str(max_rate), backend)
    return True


def set_vrr_policy(policy, backend=None):
    policy = normalize_vrr_policy(policy)
    backend = detect_backend() if backend is None else backend
    if backend != "kscreen":
        raise OSError("Adaptive Sync policies need KDE Plasma on Wayland (kscreen-doctor); "
                      "use vrr-enable or vrr-disable on X11.")
    return set_kscreen_vrr_policy(policy)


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
    if len(args) == 2 and args[0] == "vrr-policy":
        set_vrr_policy(args[1])
        return
    if args in (["vrr-enable"], ["vrr-disable"]):
        enable = args == ["vrr-enable"]
        if os.geteuid() == 0:
            # Root control service: only the X11 Xorg snippet lives here.
            if is_nixos():
                raise OSError(NIXOS_X11_VRR_HINT)
            write_xorg_vrr_config(enable)
            return
        if detect_backend() == "kscreen":
            # KScreen applies Adaptive Sync instantly for the session user:
            # no root socket, no Xorg config, no ~/.drirc, no re-login.
            set_kscreen_vrr_policy("always" if enable else "never")
            return
        if is_nixos():
            raise OSError(NIXOS_X11_VRR_HINT)
        from control_runner import request
        request("display", args)
        update_drirc(enable)
        return
    raise ValueError("Use status, rate HZ, rate-max, vrr-policy never|automatic|always, "
                     "vrr-enable, or vrr-disable.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
