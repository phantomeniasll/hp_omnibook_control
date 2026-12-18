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


class InhibitSession:
    """Acquire and cleanly release desktop idle inhibitors across backends."""

    def __init__(self, gio_loader=_load_gio, cli_acquirer=_acquire_systemd_inhibit_cli):
        self._gio_loader = gio_loader
        self._cli_acquirer = cli_acquirer
        self._releases = []
        self._session_bus = None
        self.backends = []

    def acquire(self):
        Gio, GLib = self._gio_loader()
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


def status(state_dir=None, proc_root=PROC_ROOT, now=None):
    target_dir = runtime_dir(state_dir)
    available = has_inhibit_support()
    state = read_state_file(target_dir)
    current_time = boottime() if now is None else now
    active = False
    mode = "off"
    remaining_seconds = None
    expires_at = None
    backends = []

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
                backends = [b for b in state.get("backends", []) if isinstance(b, str)]
            elif isinstance(stored_expires, (int, float)) and not isinstance(stored_expires, bool):
                rem = stored_expires - current_time
                if rem > 0:
                    active = True
                    mode = stored_mode
                    expires_at = float(stored_expires)
                    remaining_seconds = int(rem + 0.999)
                    backends = [b for b in state.get("backends", []) if isinstance(b, str)]

    if active:
        if mode == "unlimited":
            remaining_text = "∞"
            decision = "Screen kept on (unlimited)."
        else:
            remaining_text = format_remaining(remaining_seconds)
            decision = f"Screen kept on ({remaining_text} left)."
    else:
        remaining_text = ""
        decision = ""

    return {
        "available": available or active,
        "active": active,
        "mode": mode,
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
              poll_seconds=HOLD_POLL_SECONDS):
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
    wrote_state = False
    signaled_ready = False
    try:
        backends = session.acquire()
        if not backends:
            _write_ready(ready_fd, b"ERR:No screen-inhibit backend available in this session.\n")
            signaled_ready = True
            raise OSError("No screen-inhibit backend available in this session.")

        now = boottime()
        duration = MODES[canonical]
        expires_at = None if duration is None else now + duration
        state_payload = {
            "pid": my_pid,
            "start_ticks": my_ticks,
            "mode": canonical,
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


def _spawn_holder(mode, target_dir, ready_write_fd):
    return subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "hold",
            mode,
            str(target_dir),
            str(ready_write_fd),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        pass_fds=(ready_write_fd,),
    )


def set_mode(mode, state_dir=None, ready_timeout=READY_TIMEOUT_SECONDS,
             spawn_fn=_spawn_holder):
    canonical = normalize_mode(mode)
    target_dir = ensure_runtime_dir(runtime_dir(state_dir))
    lock_path = target_dir / "lock"
    if lock_path.is_symlink():
        raise OSError(f"Refusing symlink lock file: {lock_path}")
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        stop_holder(target_dir)
        if canonical == "off":
            return status(target_dir)

        r_fd, w_fd = os.pipe()
        proc = None
        try:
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
            return status(target_dir)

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


def main(args):
    if args == ["status"]:
        print(json.dumps(status()))
        return
    if len(args) == 2 and args[0] == "set":
        set_mode(args[1])
        return
    if args == ["off"]:
        set_mode("off")
        return
    if len(args) >= 3 and args[0] == "hold":
        mode = args[1]
        state_dir = args[2]
        ready_fd = int(args[3]) if len(args) >= 4 else None
        hold_mode(mode, state_dir=state_dir, ready_fd=ready_fd)
        return
    raise ValueError("Use status, off, or set off|30m|1h|2h|unlimited.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
