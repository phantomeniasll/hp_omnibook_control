"""Keep the screen awake for a timed duration or indefinitely without root."""

import errno
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from curve_control import atomic_write, boottime

MODES = {
    "off": 0,
    "30m": 30 * 60,
    "1h": 60 * 60,
    "2h": 2 * 60 * 60,
    "unlimited": None,
}
MODE_ALIASES = {
    "off": "off",
    "0": "off",
    "30m": "30m",
    "30min": "30m",
    "1h": "1h",
    "60m": "1h",
    "2h": "2h",
    "120m": "2h",
    "unlimited": "unlimited",
    "always": "unlimited",
    "inf": "unlimited",
    "infinite": "unlimited",
}
MODE_ORDER = ("30m", "1h", "2h", "unlimited", "off")
MODE_LABELS = {
    "30m": "30m",
    "1h": "1h",
    "2h": "2h",
    "unlimited": "Unlimited",
    "off": "Off",
}
PANEL_MODES = {
    "keep-bright": False,
    "bright": False,
    "on": False,
    "oled-off": True,
    "oled": True,
    "black": True,
}
OLED_DIM_SECONDS = 40
OLED_OFF_SECONDS = 60
OLED_DIM_PERCENT = 5
DPMS_RETRY_COOLDOWN = 10.0
INHIBIT_IDLE_FLAG = 8  # org.gnome.SessionManager GSM_INHIBITOR_FLAG_IDLE
APP_ID = "omnibook-thermal@omnibook"
WHO = "HP OmniBook Control"
WHY = "Keep screen on"
PROC_ROOT = Path("/proc")
HOLD_POLL_SECONDS = 30.0
READY_TIMEOUT_SECONDS = 4.0
STOP_TIMEOUT_SECONDS = 1.5


def normalize_mode(mode):
    if not isinstance(mode, str):
        raise ValueError("Keep Screen On mode must be a string.")
    canonical = MODE_ALIASES.get(mode.strip().lower())
    if canonical is None:
        raise ValueError("Choose off, 30m, 1h, 2h, or unlimited.")
    return canonical


def normalize_panel_mode(mode):
    if not isinstance(mode, str):
        raise ValueError("Panel mode must be keep-bright or oled-off.")
    key = mode.strip().lower()
    if key not in PANEL_MODES:
        raise ValueError("Choose keep-bright or oled-off.")
    return PANEL_MODES[key]


def prefs_path(path=None):
    if path is not None:
        return Path(path)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "omnibook-fan-curves" / "screen-awake.json"


def load_prefs(path=None):
    target = prefs_path(path)
    if target.is_symlink():
        return {"oled_off": False}
    try:
        data = json.loads(target.read_text())
    except (OSError, ValueError):
        return {"oled_off": False}
    if not isinstance(data, dict):
        return {"oled_off": False}
    return {"oled_off": bool(data.get("oled_off", False))}


def save_prefs(oled_off, path=None):
    target = prefs_path(path)
    if target.is_symlink() or target.parent.is_symlink():
        raise OSError(f"Refusing symlink preference path: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.parent.chmod(0o700)
    except OSError:
        pass
    payload = {"oled_off": bool(oled_off)}
    atomic_write(target, json.dumps(payload) + "\n")
    return payload


def runtime_dir(base=None):
    if base is not None:
        return Path(base)
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        candidate = Path(xdg)
        if candidate.is_dir() and not candidate.is_symlink():
            return candidate / "omnibook-screen-awake"
    run_user = Path(f"/run/user/{os.getuid()}")
    if run_user.is_dir() and not run_user.is_symlink():
        return run_user / "omnibook-screen-awake"
    return Path(tempfile.gettempdir()) / f"omnibook-screen-awake-{os.getuid()}"


def ensure_runtime_dir(path):
    target = Path(path)
    if target.is_symlink():
        raise OSError(f"Refusing symlink runtime directory: {target}")
    target.mkdir(parents=True, exist_ok=True)
    try:
        target.chmod(0o700)
    except OSError:
        pass
    return target


def read_proc_start_ticks(pid, proc_root=PROC_ROOT):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        stat_text = (Path(proc_root) / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    fields = stat_text[rparen + 1:].split()
    if len(fields) <= 19 or fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def read_proc_cmdline(pid, proc_root=PROC_ROOT):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return []
    try:
        raw = (Path(proc_root) / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode(errors="replace") for part in raw.split(b"\0") if part]


def is_holder_process(pid, expected_ticks, proc_root=PROC_ROOT):
    if (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
            or isinstance(expected_ticks, bool) or not isinstance(expected_ticks, int)):
        return False
    if read_proc_start_ticks(pid, proc_root) != expected_ticks:
        return False
    cmdline = read_proc_cmdline(pid, proc_root)
    if not cmdline:
        return False
    has_script = any(arg.endswith("screen_awake.py") or arg.endswith("screen-awake")
                     for arg in cmdline)
    return has_script and "hold" in cmdline


def read_state_file(state_dir):
    path = Path(state_dir) / "state.json"
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def remove_state_file(state_dir, expected_pid=None, expected_ticks=None):
    path = Path(state_dir) / "state.json"
    if path.is_symlink():
        return
    if expected_pid is not None:
        current = read_state_file(state_dir)
        if (not current or current.get("pid") != expected_pid
                or current.get("start_ticks") != expected_ticks):
            return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def has_inhibit_support():
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    if Path(f"/run/user/{os.getuid()}/bus").exists():
        return True
    return bool(shutil.which("systemd-inhibit"))


def format_remaining(seconds):
    if seconds is None:
        return "∞"
    if seconds <= 0:
        return "0m"
    total_mins = max(1, (int(seconds) + 59) // 60)
    if total_mins >= 60:
        hours, mins = divmod(total_mins, 60)
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    return f"{total_mins}m"


def _load_gio():
    try:
        from gi.repository import Gio, GLib
    except Exception:
        return None, None
    return Gio, GLib


def _acquire_session_manager(session_bus, Gio, GLib):
    try:
        reply = session_bus.call_sync(
            "org.gnome.SessionManager",
            "/org/gnome/SessionManager",
            "org.gnome.SessionManager",
            "Inhibit",
            GLib.Variant("(susu)", (APP_ID, 0, WHY, INHIBIT_IDLE_FLAG)),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        cookie = int(reply.unpack()[0])
    except Exception:
        return None

    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        try:
            session_bus.call_sync(
                "org.gnome.SessionManager",
                "/org/gnome/SessionManager",
                "org.gnome.SessionManager",
                "Uninhibit",
                GLib.Variant("(u)", (cookie,)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except Exception:
            pass

    return release


def _acquire_screensaver(session_bus, Gio, GLib):
    try:
        reply = session_bus.call_sync(
            "org.freedesktop.ScreenSaver",
            "/org/freedesktop/ScreenSaver",
            "org.freedesktop.ScreenSaver",
            "Inhibit",
            GLib.Variant("(ss)", (WHO, WHY)),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        cookie = int(reply.unpack()[0])
    except Exception:
        return None

    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        try:
            session_bus.call_sync(
                "org.freedesktop.ScreenSaver",
                "/org/freedesktop/ScreenSaver",
                "org.freedesktop.ScreenSaver",
                "UnInhibit",
                GLib.Variant("(u)", (cookie,)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except Exception:
            pass

    return release


def _acquire_logind(system_bus, Gio, GLib):
    try:
        _reply, fd_list = system_bus.call_with_unix_fd_list_sync(
            "org.freedesktop.login1",
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            "Inhibit",
            GLib.Variant("(ssss)", ("idle", WHO, WHY, "block")),
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
            None,
        )
        if fd_list is None:
            return None
        fds = list(fd_list.steal_fds())
        if not fds:
            return None
    except Exception:
        return None

    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass

    return release


def _acquire_systemd_inhibit_cli():
    binary = shutil.which("systemd-inhibit")
    if not binary:
        return None
    try:
        proc = subprocess.Popen(
            [
                binary,
                "--what=idle",
                f"--who={WHO}",
                f"--why={WHY}",
                "--mode=block",
                sys.executable,
                "-c",
                "import sys; sys.stdin.read()",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None

    time.sleep(0.05)
    if proc.poll() is not None:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        return None

    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass

    return release


def read_idle_ms(session_bus, Gio):
    if session_bus is None or Gio is None:
        return None
    targets = (
        ("org.cinnamon.Muffin.IdleMonitor", "/org/cinnamon/Muffin/IdleMonitor/Core", "org.cinnamon.Muffin.IdleMonitor"),
        ("org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core", "org.gnome.Mutter.IdleMonitor"),
    )
    for dest, obj_path, iface in targets:
        try:
            reply = session_bus.call_sync(
                dest, obj_path, iface, "GetIdletime",
                None, None, Gio.DBusCallFlags.NONE, 1500, None,
            )
            value = int(reply.unpack()[0])
            if value >= 0:
                return value
        except Exception:
            continue
    return None


def read_brightness_percent(session_bus, Gio):
    if session_bus is None or Gio is None:
        return None
    try:
        reply = session_bus.call_sync(
            "org.cinnamon.SettingsDaemon.Power",
            "/org/cinnamon/SettingsDaemon/Power",
            "org.cinnamon.SettingsDaemon.Power.Screen",
            "GetPercentage",
            None, None, Gio.DBusCallFlags.NONE, 1500, None,
        )
        value = int(reply.unpack()[0])
        return max(0, min(100, value))
    except Exception:
        return None


def write_brightness_percent(session_bus, Gio, GLib, percent):
    if session_bus is None or Gio is None or GLib is None:
        return False
    clamped = max(0, min(100, int(percent)))
    try:
        session_bus.call_sync(
            "org.cinnamon.SettingsDaemon.Power",
            "/org/cinnamon/SettingsDaemon/Power",
            "org.cinnamon.SettingsDaemon.Power.Screen",
            "SetPercentage",
            GLib.Variant("(u)", (clamped,)),
            None, Gio.DBusCallFlags.NONE, 1500, None,
        )
        return True
    except Exception:
        return False


def dpms_force_off(runner=subprocess.run, which=shutil.which, env=None):
    active_env = os.environ if env is None else env
    if not active_env.get("DISPLAY"):
        return False
    xset = which("xset")
    if not xset:
        return False
    try:
        result = runner(
            [xset, "dpms", "force", "off"],
            capture_output=True, text=True, timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class OledIdleController:
    """Dim OLED panel after idle warning, power panel off via DPMS, restore on activity."""

    def __init__(
        self,
        get_idle_ms,
        get_brightness,
        set_brightness,
        dpms_off=dpms_force_off,
        dim_seconds=OLED_DIM_SECONDS,
        off_seconds=OLED_OFF_SECONDS,
        dim_percent=OLED_DIM_PERCENT,
        dpms_cooldown=DPMS_RETRY_COOLDOWN,
        clock=time.monotonic,
    ):
        self._get_idle_ms = get_idle_ms
        self._get_brightness = get_brightness
        self._set_brightness = set_brightness
        self._dpms_off = dpms_off
        self.dim_seconds = float(dim_seconds)
        self.off_seconds = max(self.dim_seconds, float(off_seconds))
        self.dim_percent = max(0, min(100, int(dim_percent)))
        self.dpms_cooldown = float(dpms_cooldown)
        self._clock = clock
        self.panel_state = "on"
        self.saved_brightness = None
        self._last_dpms_attempt = None

    def _safe_idle_ms(self):
        try:
            value = self._get_idle_ms()
        except Exception:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return None
        return int(value)

    def _safe_get_brightness(self):
        try:
            value = self._get_brightness()
        except Exception:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return max(0, min(100, value))

    def _safe_set_brightness(self, percent):
        try:
            return bool(self._set_brightness(percent))
        except Exception:
            return False

    def _safe_dpms_off(self):
        try:
            return bool(self._dpms_off())
        except Exception:
            return False

    def step(self):
        idle_ms = self._safe_idle_ms()
        if idle_ms is None:
            return self.panel_state, None
        idle_s = idle_ms / 1000.0
        if idle_s < self.dim_seconds:
            if self.panel_state != "on":
                self.restore()
            return self.panel_state, idle_ms

        if self.panel_state == "on":
            current = self._safe_get_brightness()
            if current is not None and current > self.dim_percent:
                if self._safe_set_brightness(self.dim_percent):
                    self.saved_brightness = current
            self.panel_state = "dimmed"

        if idle_s >= self.off_seconds and self.panel_state != "off":
            now = self._clock()
            if (self._last_dpms_attempt is None
                    or (now - self._last_dpms_attempt) >= self.dpms_cooldown):
                self._last_dpms_attempt = now
                if self._safe_dpms_off():
                    self.panel_state = "off"

        return self.panel_state, idle_ms

    def next_poll_seconds(self, idle_ms, max_poll):
        if self.panel_state == "off":
            return min(1.0, max_poll)
        if self.panel_state == "dimmed":
            return min(0.5, max_poll)
        if idle_ms is None:
            return min(5.0, max_poll)
        until_dim = max(0.5, self.dim_seconds - (idle_ms / 1000.0))
        return min(until_dim, 5.0, max_poll)

    def restore(self):
        if self.saved_brightness is not None:
            target = self.saved_brightness
            self.saved_brightness = None
            self._safe_set_brightness(target)
        self.panel_state = "on"
        self._last_dpms_attempt = None


class InhibitSession:
    """Acquire and cleanly release desktop idle inhibitors across backends."""

    def __init__(self, gio_loader=_load_gio, cli_acquirer=_acquire_systemd_inhibit_cli):
        self._gio_loader = gio_loader
        self._cli_acquirer = cli_acquirer
        self._releases = []
        self._session_bus = None
        self._gio = None
        self._glib = None
        self.backends = []

    def acquire(self):
        Gio, GLib = self._gio_loader()
        self._gio = Gio
        self._glib = GLib
        if Gio is not None and GLib is not None:
            try:
                session_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except Exception:
                session_bus = None
            if session_bus is not None:
                try:
                    session_bus.set_exit_on_close(False)
                except Exception:
                    pass
                self._session_bus = session_bus
                sm_release = _acquire_session_manager(session_bus, Gio, GLib)
                if sm_release is not None:
                    self._releases.append(sm_release)
                    self.backends.append("session-manager")
                ss_release = _acquire_screensaver(session_bus, Gio, GLib)
                if ss_release is not None:
                    self._releases.append(ss_release)
                    self.backends.append("screensaver")
            try:
                system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except Exception:
                system_bus = None
            if system_bus is not None:
                logind_release = _acquire_logind(system_bus, Gio, GLib)
                if logind_release is not None:
                    self._releases.append(logind_release)
                    self.backends.append("logind")

        if "logind" not in self.backends:
            cli_release = self._cli_acquirer()
            if cli_release is not None:
                self._releases.append(cli_release)
                self.backends.append("systemd-inhibit")

        return list(self.backends)

    def session_closed(self):
        if self._session_bus is None:
            return False
        try:
            return bool(self._session_bus.is_closed())
        except Exception:
            return False

    def make_oled_controller(self):
        return OledIdleController(
            get_idle_ms=lambda: read_idle_ms(self._session_bus, self._gio),
            get_brightness=lambda: read_brightness_percent(self._session_bus, self._gio),
            set_brightness=lambda pct: write_brightness_percent(self._session_bus, self._gio, self._glib, pct),
            dpms_off=dpms_force_off,
        )

    def release(self):
        callbacks = list(reversed(self._releases))
        self._releases.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self.release()
        return False


def stop_holder(state_dir=None, proc_root=PROC_ROOT, kill_fn=os.kill,
                timeout=STOP_TIMEOUT_SECONDS):
    target_dir = runtime_dir(state_dir)
    state = read_state_file(target_dir)
    if not state:
        remove_state_file(target_dir)
        return False

    pid = state.get("pid")
    ticks = state.get("start_ticks")
    if not is_holder_process(pid, ticks, proc_root):
        remove_state_file(target_dir)
        return False

    try:
        kill_fn(pid, signal.SIGTERM)
    except ProcessLookupError:
        remove_state_file(target_dir)
        return True
    except PermissionError:
        remove_state_file(target_dir)
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_holder_process(pid, ticks, proc_root):
            remove_state_file(target_dir)
            return True
        time.sleep(0.05)

    if is_holder_process(pid, ticks, proc_root):
        try:
            kill_fn(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    remove_state_file(target_dir)
    return True


def status(state_dir=None, proc_root=PROC_ROOT, now=None, prefs=None):
    target_dir = runtime_dir(state_dir)
    available = has_inhibit_support()
    pref_oled_off = load_prefs(prefs)["oled_off"]
    state = read_state_file(target_dir)
    current_time = boottime() if now is None else now
    active = False
    mode = "off"
    remaining_seconds = None
    expires_at = None
    backends = []
    oled_off = pref_oled_off

    if state:
        pid = state.get("pid")
        ticks = state.get("start_ticks")
        stored_mode = state.get("mode")
        stored_expires = state.get("expires_at")
        if (stored_mode in MODES and stored_mode != "off"
                and is_holder_process(pid, ticks, proc_root)):
            if stored_expires is None:
                active = True
                mode = stored_mode
                oled_off = bool(state.get("oled_off", False))
                backends = [b for b in state.get("backends", []) if isinstance(b, str)]
            elif isinstance(stored_expires, (int, float)) and not isinstance(stored_expires, bool):
                rem = stored_expires - current_time
                if rem > 0:
                    active = True
                    mode = stored_mode
                    oled_off = bool(state.get("oled_off", False))
                    expires_at = float(stored_expires)
                    remaining_seconds = int(rem + 0.999)
                    backends = [b for b in state.get("backends", []) if isinstance(b, str)]

    if active:
        if mode == "unlimited":
            remaining_text = "∞"
            decision = (
                f"System awake (unlimited); OLED dims at {OLED_DIM_SECONDS}s, off at {OLED_OFF_SECONDS}s."
                if oled_off else "Screen kept on (unlimited)."
            )
        else:
            remaining_text = format_remaining(remaining_seconds)
            decision = (
                f"System awake ({remaining_text} left); OLED dims at {OLED_DIM_SECONDS}s, off at {OLED_OFF_SECONDS}s."
                if oled_off else f"Screen kept on ({remaining_text} left)."
            )
    else:
        remaining_text = ""
        decision = ""

    return {
        "available": available or active,
        "active": active,
        "mode": mode,
        "oled_off": oled_off,
        "dim_seconds": OLED_DIM_SECONDS,
        "off_seconds": OLED_OFF_SECONDS,
        "remaining_seconds": remaining_seconds,
        "remaining_text": remaining_text,
        "expires_at": expires_at,
        "backends": backends,
        "decision": decision,
    }


def _write_ready(ready_fd, payload):
    if ready_fd is None:
        return
    try:
        os.write(ready_fd, payload)
    except OSError:
        pass
    finally:
        try:
            os.close(ready_fd)
        except OSError:
            pass


def hold_mode(mode, state_dir=None, ready_fd=None, session_factory=InhibitSession,
              poll_seconds=HOLD_POLL_SECONDS, oled_off=False, duration_override=None,
              oled_controller_factory=None):
    canonical = normalize_mode(mode)
    if canonical == "off":
        _write_ready(ready_fd, b"ERR:Cannot hold off mode.\n")
        raise ValueError("Cannot hold off mode.")

    target_dir = ensure_runtime_dir(runtime_dir(state_dir))
    stop_r, stop_w = os.pipe()
    os.set_blocking(stop_r, False)
    os.set_blocking(stop_w, False)

    def on_signal(_signum, _frame):
        try:
            os.write(stop_w, b"\0")
        except OSError:
            pass

    previous_handlers = {}
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            previous_handlers[sig] = signal.signal(sig, on_signal)
        except (OSError, ValueError):
            pass

    my_pid = os.getpid()
    my_ticks = read_proc_start_ticks(my_pid)
    session = session_factory()
    oled = None
    wrote_state = False
    signaled_ready = False
    try:
        backends = session.acquire()
        if not backends:
            _write_ready(ready_fd, b"ERR:No screen-inhibit backend available in this session.\n")
            signaled_ready = True
            raise OSError("No screen-inhibit backend available in this session.")

        if oled_off:
            if oled_controller_factory is not None:
                oled = oled_controller_factory()
            elif hasattr(session, "make_oled_controller"):
                oled = session.make_oled_controller()

        now = boottime()
        if canonical == "unlimited":
            duration = None
        elif duration_override is not None:
            duration = max(0.05, float(duration_override))
        else:
            duration = MODES[canonical]
        expires_at = None if duration is None else now + duration
        state_payload = {
            "pid": my_pid,
            "start_ticks": my_ticks,
            "mode": canonical,
            "oled_off": bool(oled_off),
            "started_at": now,
            "expires_at": expires_at,
            "backends": list(backends),
        }
        atomic_write(target_dir / "state.json", json.dumps(state_payload) + "\n")
        wrote_state = True
        _write_ready(ready_fd, b"OK\n")
        signaled_ready = True

        while True:
            if session.session_closed():
                break
            if expires_at is not None:
                remaining = expires_at - boottime()
                if remaining <= 0:
                    break
                timeout = min(remaining, poll_seconds)
            else:
                timeout = poll_seconds
            if oled is not None:
                _, idle_ms = oled.step()
                timeout = oled.next_poll_seconds(idle_ms, timeout)
            try:
                ready, _, _ = select.select([stop_r], [], [], max(0.0, timeout))
            except InterruptedError:
                continue
            if ready:
                try:
                    os.read(stop_r, 4096)
                except OSError:
                    pass
                break
    except Exception as error:
        if not signaled_ready:
            _write_ready(ready_fd, f"ERR:{error}\n".encode(errors="replace"))
        raise
    finally:
        if oled is not None:
            try:
                oled.restore()
            except Exception:
                pass
        session.release()
        if wrote_state:
            remove_state_file(target_dir, expected_pid=my_pid, expected_ticks=my_ticks)
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
        for fd in (stop_r, stop_w):
            try:
                os.close(fd)
            except OSError:
                pass


def _spawn_holder(mode, target_dir, ready_write_fd, oled_off=False, duration_override=None):
    argv = [
        sys.executable,
        str(Path(__file__).resolve()),
        "hold",
        mode,
        str(target_dir),
        str(ready_write_fd),
    ]
    if oled_off:
        argv.append("--oled-off")
    if duration_override is not None:
        argv.extend(["--duration", f"{float(duration_override):.3f}"])
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        pass_fds=(ready_write_fd,),
    )


def set_mode(mode, state_dir=None, ready_timeout=READY_TIMEOUT_SECONDS,
             spawn_fn=_spawn_holder, oled_off=None, prefs=None, duration_override=None):
    canonical = normalize_mode(mode)
    effective_oled = load_prefs(prefs)["oled_off"] if oled_off is None else bool(oled_off)
    target_dir = ensure_runtime_dir(runtime_dir(state_dir))
    lock_path = target_dir / "lock"
    if lock_path.is_symlink():
        raise OSError(f"Refusing symlink lock file: {lock_path}")
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        stop_holder(target_dir)
        if canonical == "off":
            return status(target_dir, prefs=prefs)

        r_fd, w_fd = os.pipe()
        proc = None
        try:
            if spawn_fn is _spawn_holder:
                proc = _spawn_holder(
                    canonical, target_dir, w_fd,
                    oled_off=effective_oled, duration_override=duration_override,
                )
            else:
                proc = spawn_fn(canonical, target_dir, w_fd)
        except OSError:
            os.close(r_fd)
            os.close(w_fd)
            raise
        os.close(w_fd)

        chunks = bytearray()
        deadline = time.monotonic() + ready_timeout
        try:
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                try:
                    ready, _, _ = select.select([r_fd], [], [], max(0.0, remaining))
                except InterruptedError:
                    continue
                if not ready:
                    break
                data = os.read(r_fd, 4096)
                if not data:
                    break
                chunks.extend(data)
                if b"\n" in chunks:
                    break
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass

        reply = chunks.decode(errors="replace").strip()
        if reply == "OK":
            return status(target_dir, prefs=prefs)

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
        stop_holder(target_dir)
        if reply.startswith("ERR:"):
            raise OSError(reply[4:] or "Could not enable Keep Screen On.")
        raise OSError("Timed out starting the Keep Screen On inhibitor.")


def set_panel_mode(panel_mode, state_dir=None, prefs=None,
                   ready_timeout=READY_TIMEOUT_SECONDS, spawn_fn=_spawn_holder):
    oled_off = normalize_panel_mode(panel_mode)
    save_prefs(oled_off, prefs)
    current = status(state_dir, prefs=prefs)
    if not current["active"]:
        return current
    if current["oled_off"] == oled_off:
        return current
    if current["mode"] == "unlimited":
        return set_mode(
            "unlimited", state_dir=state_dir, ready_timeout=ready_timeout,
            spawn_fn=spawn_fn, oled_off=oled_off, prefs=prefs,
        )
    remaining = max(1.0, float(current["expires_at"]) - boottime())
    return set_mode(
        current["mode"], state_dir=state_dir, ready_timeout=ready_timeout,
        spawn_fn=spawn_fn, oled_off=oled_off, prefs=prefs, duration_override=remaining,
    )


def main(args):
    if args == ["status"]:
        print(json.dumps(status()))
        return
    if args == ["off"]:
        set_mode("off")
        return
    if len(args) in (2, 3) and args[0] == "set":
        oled_override = None
        if len(args) == 3:
            if args[2] == "--oled-off":
                oled_override = True
            elif args[2] == "--keep-bright":
                oled_override = False
            else:
                raise ValueError("Use --oled-off or --keep-bright.")
            save_prefs(oled_override)
        set_mode(args[1], oled_off=oled_override)
        return
    if len(args) == 2 and args[0] == "panel":
        set_panel_mode(args[1])
        return
    if len(args) >= 3 and args[0] == "hold":
        mode = args[1]
        state_dir = args[2]
        ready_fd = None
        oled_off = False
        duration_override = None
        index = 3
        if index < len(args) and not args[index].startswith("--"):
            ready_fd = int(args[index])
            index += 1
        while index < len(args):
            token = args[index]
            if token == "--oled-off":
                oled_off = True
                index += 1
            elif token == "--duration" and index + 1 < len(args):
                duration_override = float(args[index + 1])
                index += 2
            else:
                raise ValueError(f"Unknown hold option: {token}")
        hold_mode(
            mode, state_dir=state_dir, ready_fd=ready_fd,
            oled_off=oled_off, duration_override=duration_override,
        )
        return
    raise ValueError("Use status, off, set off|30m|1h|2h|unlimited, or panel keep-bright|oled-off.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
