#!/usr/bin/env python3
"""
Precision OLED grayscale + brightness + refresh-rate / VRR power benchmark
for KDE Plasma 6 (Wayland).

Uses a borderless PySide6 fullscreen solid-color window (hidden cursor),
kscreen-doctor for atomic refresh-rate / Adaptive Sync / brightness switching,
KDE ScreenSaver + systemd-inhibit to block dimming/DPMS/sleep, and
edge-synchronized (tic-to-tic) BAT0/energy_now sampling to eliminate the
10 mWh quantization error seen in fixed-duration runs.

Optional measurement modes:
  --apu-only   run plugged in: BAT0 is ignored and only the amdgpu hwmon APU
               PPT (power1_average) is reported -- no panel/total power.
  --min-mwh N  energy-budget windows: keep sampling a step until the BAT0
               energy delta reaches N mWh (or --max-s elapses).
  --repeats N / --order abba   repeat the sweep (alternating direction for
               ABBA drift cancellation) and print mean +/- spread per step.
Per-step CPU busy % (/proc/stat) and RAPL package power (if readable) are
logged; steps whose CPU busy % spiked are flagged "noisy".

The pure helpers (sensor discovery, scheduling, window rule, stats, noise
flag) do not need PySide6 or kscreen-doctor and are unit-tested in
tests/test_oled_bench.py.
"""

import argparse
import glob
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# PySide6 is imported lazily (see create_window_class / main) so the pure
# helpers can be imported and tested with a plain python3.

SYSFS_ROOT = Path("/")
BAT_DIR = Path("/sys/class/power_supply/BAT0")
BL_DIR = Path("/sys/class/backlight/amdgpu_bl1")
KSCREEN_VRR_MAP = {0: "never", 1: "always", 2: "automatic"}


def kscreen_env() -> dict[str, str]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "wayland"
    return env


def find_amdgpu_ppt_path(root: Path = SYSFS_ROOT) -> Path | None:
    """Return the amdgpu hwmon APU power file (microwatts), or None.

    Prefers the hwmon whose ``name`` is ``amdgpu`` under /sys/class/hwmon and
    ``power1_average`` over ``power1_input``; falls back to the DRM device
    hwmon directories.  ``root`` allows a fake sysfs tree in tests.
    """
    root = Path(root)
    candidates: list[Path] = []
    for hwmon in sorted((root / "sys/class/hwmon").glob("hwmon*")):
        if read_str(hwmon / "name") == "amdgpu":
            candidates.append(hwmon)
    candidates += [Path(h) for h in sorted(glob.glob(str(root / "sys/class/drm/card*/device/hwmon/hwmon*")))]
    for hwmon in candidates:
        for name in ("power1_average", "power1_input"):
            p = hwmon / name
            if p.is_file() and read_int(p) is not None:
                return p
    return None


def find_rapl_energy_path(root: Path = SYSFS_ROOT) -> Path | None:
    """Return a readable RAPL package ``energy_uj`` file, or None.

    On many AMD systems the powercap files exist but are root-only; an
    unreadable file is treated as absent.
    """
    root = Path(root)
    zones = sorted((root / "sys/class/powercap").glob("*rapl*"))
    # Prefer package zones, then anything else that exposes energy_uj.
    zones.sort(key=lambda z: (not read_str(z / "name").startswith("package"), z.name))
    for zone in zones:
        p = zone / "energy_uj"
        if p.is_file() and read_int(p) is not None:
            return p
    return None


def read_cpu_times(root: Path = SYSFS_ROOT) -> tuple[int, int] | None:
    """Return (busy, total) jiffies from the aggregate ``cpu`` line of /proc/stat."""
    try:
        first = (Path(root) / "proc/stat").read_text().splitlines()[0].split()
    except Exception:
        return None
    if not first or first[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in first[1:9]]  # user..steal (guest is already in user)
    except ValueError:
        return None
    vals += [0] * (8 - len(vals))
    idle = vals[3] + vals[4]  # idle + iowait
    total = sum(vals)
    return total - idle, total


def cpu_busy_pct(prev: tuple[int, int] | None, cur: tuple[int, int] | None) -> float | None:
    if prev is None or cur is None:
        return None
    d_total = cur[1] - prev[1]
    if d_total <= 0:
        return None
    return max(0.0, min(100.0, (cur[0] - prev[0]) * 100.0 / d_total))


def rapl_delta_uj(e0: int, e1: int, max_range_uj: int | None) -> int:
    """Energy delta handling a single counter wrap-around."""
    if e1 >= e0:
        return e1 - e0
    if max_range_uj:
        return max_range_uj - e0 + e1
    return 0


def find_fan_rpm_path() -> Path | None:
    for p in sorted(Path("/sys/bus/acpi/devices").glob("PNP0C0B:*/fan_speed_rpm")):
        if p.is_file():
            return p
    return None


def read_int(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return int(path.read_text().strip())
    except Exception:
        return None


def read_str(path: Path) -> str:
    try:
        return path.read_text().strip()
    except Exception:
        return ""


def query_kscreen() -> dict:
    res = subprocess.run(
        ["kscreen-doctor", "-j"],
        capture_output=True,
        text=True,
        env=kscreen_env(),
        timeout=10,
    )
    if res.returncode != 0:
        raise RuntimeError(f"kscreen-doctor -j failed: {res.stderr.strip()}")
    data = json.loads(res.stdout)
    outputs = data.get("outputs") or []
    edp = None
    for out in outputs:
        if out.get("connected") and out.get("enabled") and str(out.get("name", "")).lower().startswith("edp"):
            edp = out
            break
    if edp is None:
        raise RuntimeError("No active connected eDP output found in kscreen-doctor -j")

    current_id = str(edp.get("currentModeId", ""))
    modes = edp.get("modes") or []
    current_mode = next((m for m in modes if str(m.get("id")) == current_id), None)
    if current_mode is None:
        raise RuntimeError(f"Current mode id {current_id!r} not found in modes list")

    cur_size = current_mode["size"]
    preferred = [str(x) for x in (edp.get("preferredModes") or [])]

    # Map rounded Hz -> best mode id at current resolution (prefer preferredModes).
    rate_to_mode: dict[int, tuple[str, float]] = {}
    for m in modes:
        if m.get("size") != cur_size:
            continue
        hz = float(m["refreshRate"])
        rounded = round(hz)
        mid = str(m["id"])
        if rounded not in rate_to_mode:
            rate_to_mode[rounded] = (mid, hz)
        else:
            prev_id, prev_hz = rate_to_mode[rounded]
            prev_pref = preferred.index(prev_id) if prev_id in preferred else 999
            cur_pref = preferred.index(mid) if mid in preferred else 999
            if cur_pref < prev_pref or (cur_pref == prev_pref and abs(hz - rounded) < abs(prev_hz - rounded)):
                rate_to_mode[rounded] = (mid, hz)

    vrr_raw = edp.get("vrrPolicy")
    vrr_policy = KSCREEN_VRR_MAP.get(vrr_raw, "unknown")
    br = edp.get("brightness")
    brightness_pct = round(float(br) * 100) if br is not None else None

    return {
        "output": edp["name"],
        "mode_id": current_id,
        "hz": float(current_mode["refreshRate"]),
        "hz_rounded": round(float(current_mode["refreshRate"])),
        "vrr_policy": vrr_policy,
        "brightness_pct": brightness_pct,
        "rate_to_mode": rate_to_mode,
        "resolution": f"{cur_size['width']}x{cur_size['height']}",
    }


def apply_display(output: str, mode_id: str, vrr_policy: str, brightness_pct: int) -> None:
    cmd = [
        "kscreen-doctor",
        f"output.{output}.mode.{mode_id}",
        f"output.{output}.vrrpolicy.{vrr_policy}",
        f"output.{output}.brightness.{int(brightness_pct)}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, env=kscreen_env(), timeout=10)
    if res.returncode != 0:
        raise RuntimeError(f"kscreen-doctor failed: {res.stderr.strip()}")


def start_inhibitors() -> tuple[str | None, subprocess.Popen | None]:
    cookie = None
    if shutil.which("qdbus"):
        res = subprocess.run(
            [
                "qdbus",
                "org.freedesktop.ScreenSaver",
                "/ScreenSaver",
                "org.freedesktop.ScreenSaver.Inhibit",
                "oled_gray_bench_kde",
                "OLED power benchmark",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            m = re.search(r"(\d+)", res.stdout)
            if m:
                cookie = m.group(1)

    inhibit_proc = None
    if shutil.which("systemd-inhibit"):
        inhibit_proc = subprocess.Popen(
            [
                "systemd-inhibit",
                "--what=idle:sleep:handle-lid-switch",
                "--who=oled_gray_bench_kde",
                "--why=OLED power benchmark",
                "--mode=block",
                "cat",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return cookie, inhibit_proc


def stop_inhibitors(cookie: str | None, inhibit_proc: subprocess.Popen | None) -> None:
    if cookie and shutil.which("qdbus"):
        try:
            subprocess.run(
                [
                    "qdbus",
                    "org.freedesktop.ScreenSaver",
                    "/ScreenSaver",
                    "org.freedesktop.ScreenSaver.UnInhibit",
                    cookie,
                ],
                capture_output=True,
                timeout=5,
            )
        except Exception:
            pass
    if inhibit_proc is not None:
        try:
            if inhibit_proc.stdin:
                inhibit_proc.stdin.close()
            inhibit_proc.wait(timeout=3)
        except Exception:
            try:
                inhibit_proc.terminate()
            except Exception:
                pass


def summarize(values: list[float]) -> dict | None:
    """Mean / sample SD / min / max / spread for a list of numbers (None if empty)."""
    vals = [float(v) for v in values if v is not None and v == v]
    if not vals:
        return None
    return {
        "n": len(vals),
        "mean": statistics.mean(vals),
        "sd": statistics.stdev(vals) if len(vals) > 1 else 0.0,
        "min": min(vals),
        "max": max(vals),
        "spread": max(vals) - min(vals),
    }


def window_should_stop(
    elapsed_s: float,
    de_mwh: float,
    edge_now: bool,
    min_s: float,
    max_s: float,
    min_mwh: float | None = None,
) -> bool:
    """Stopping rule for a tic-to-tic battery window.

    Stop on an energy_now edge once ``min_s`` has elapsed and (if set) the
    energy delta reached ``min_mwh``; always stop at ``max_s``.
    """
    if elapsed_s >= max_s:
        return True
    if not edge_now or elapsed_s < min_s:
        return False
    if min_mwh is not None and de_mwh < min_mwh:
        return False
    return True


def default_max_s(min_s: float, min_mwh: float | None) -> float:
    """Default hard cap for a window: min_s + 25 s, or >= 300 s for energy budgets."""
    if min_mwh is None:
        return min_s + 25.0
    return max(min_s + 25.0, 300.0)


def build_schedule(
    brightnesses: list[int],
    grays: list[int],
    modes: list[tuple[int, str]],
    repeats: int = 1,
    order: str = "nested",
) -> list[dict]:
    """Flatten the sweep into steps.

    ``nested`` repeats brightness > gray > mode in the same direction every
    pass (the historical order).  ``abba`` reverses every second pass so
    linear drift (battery temperature, background load) cancels in the
    per-step mean; use an even ``repeats`` for full cancellation.
    """
    if order not in ("nested", "abba"):
        raise ValueError(f"Unsupported order: {order!r}")
    base = [(br, g, hz, pol) for br in brightnesses for g in grays for hz, pol in modes]
    steps: list[dict] = []
    for rep in range(max(1, int(repeats))):
        seq = base if order == "nested" or rep % 2 == 0 else list(reversed(base))
        for br, g, hz, pol in seq:
            steps.append({"brightness_pct": br, "gray_pct": g, "hz": hz, "vrr": pol, "repeat": rep})
    return steps


def noise_threshold(busy_values: list[float | None], abs_pct: float = 10.0, rel_factor: float = 2.0) -> float:
    """CPU busy % above which a step counts as noisy: max(abs_pct, rel_factor x median)."""
    vals = [v for v in busy_values if v is not None]
    if not vals:
        return abs_pct
    return max(abs_pct, rel_factor * statistics.median(vals))


def flag_noisy_steps(
    rows: list[dict], abs_pct: float = 10.0, rel_factor: float = 2.0, peak_pct: float = 50.0
) -> float:
    """Set ``row["noisy"]`` when the step's mean CPU busy % exceeds the
    threshold (see noise_threshold) or any 0.5 s sub-interval peaked above
    ``peak_pct``.  Returns the mean-busy threshold used."""
    thr = noise_threshold([r.get("cpu_busy_pct") for r in rows], abs_pct, rel_factor)
    for r in rows:
        busy = r.get("cpu_busy_pct")
        peak = r.get("cpu_busy_peak_pct")
        r["noisy"] = bool((busy is not None and busy > thr) or (peak is not None and peak > peak_pct))
    return thr


STEP_KEY = ("brightness_pct", "gray_pct", "requested_hz", "requested_vrr")


def summarize_repeats(rows: list[dict], fields: tuple[str, ...]) -> list[dict]:
    """Group rows by step (brightness, gray, Hz, VRR) and summarize ``fields``.

    Groups keep first-seen order; noisy rows are counted but still included.
    """
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(r.get(k) for k in STEP_KEY), []).append(r)
    out = []
    for key, grp in groups.items():
        entry = dict(zip(STEP_KEY, key))
        entry["n"] = len(grp)
        entry["noisy_n"] = sum(1 for r in grp if r.get("noisy"))
        for f in fields:
            st = summarize([r.get(f) for r in grp])
            entry[f] = {k: round(v, 3) if isinstance(v, float) else v for k, v in st.items()} if st else None
        out.append(entry)
    return out


def fmt_stat(st: dict | None, unit: str = "W") -> str:
    if not st:
        return "n/a"
    if st["n"] < 2:
        return f"{st['mean']:.2f} {unit}"
    return f"{st['mean']:.2f} ± {st['sd']:.2f} {unit} ({st['min']:.2f}–{st['max']:.2f}, n={st['n']})"


class StepSampler:
    """Collects APU PPT / backlight / fan / CPU-busy / RAPL samples for one step."""

    def __init__(
        self,
        ppt_path: Path | None,
        fan_path: Path | None,
        bl_dir: Path | None = None,
        proc_root: Path = SYSFS_ROOT,
        rapl_path: Path | None = None,
        interval_s: float = 0.5,
    ):
        self.ppt_path = ppt_path
        self.fan_path = fan_path
        self.bl_dir = BL_DIR if bl_dir is None else bl_dir
        self.proc_root = proc_root
        self.rapl_path = rapl_path
        self.interval_s = interval_s
        self.ppts: list[float] = []
        self.bls: list[int] = []
        self.fans: list[int] = []
        self.busy: list[float] = []
        self.last_t: float | None = None
        self.cpu_first = self.cpu_prev = None
        self.rapl_first: tuple[float, int] | None = None
        self.rapl_last: tuple[float, int] | None = None

    def start(self, now: float) -> None:
        self.cpu_first = self.cpu_prev = read_cpu_times(self.proc_root)
        e = read_int(self.rapl_path)
        if e is not None:
            self.rapl_first = self.rapl_last = (now, e)

    def maybe_sample(self, now: float) -> None:
        if self.last_t is not None and now - self.last_t < self.interval_s:
            return
        v = read_int(self.ppt_path)
        if v is not None:
            self.ppts.append(v / 1e6)
        bl = read_int(self.bl_dir / "brightness")
        if bl is not None:
            self.bls.append(bl)
        rpm = read_int(self.fan_path)
        if rpm is not None:
            self.fans.append(rpm)
        cpu = read_cpu_times(self.proc_root)
        b = cpu_busy_pct(self.cpu_prev, cpu)
        if b is not None:
            self.busy.append(b)
        if cpu is not None:
            self.cpu_prev = cpu
        e = read_int(self.rapl_path)
        if e is not None:
            self.rapl_last = (now, e)
        self.last_t = now

    def finish(self) -> dict:
        ppt = summarize(self.ppts)
        bl_max = read_int(self.bl_dir / "max_brightness") or 1
        busy = cpu_busy_pct(self.cpu_first, self.cpu_prev)
        rapl_w = None
        if self.rapl_first and self.rapl_last and self.rapl_last[0] > self.rapl_first[0]:
            max_range = read_int(self.rapl_path.parent / "max_energy_range_uj") if self.rapl_path else None
            d_uj = rapl_delta_uj(self.rapl_first[1], self.rapl_last[1], max_range)
            rapl_w = round(d_uj / 1e6 / (self.rapl_last[0] - self.rapl_first[0]), 3)
        return {
            "apu_ppt_w": round(ppt["mean"], 3) if ppt else float("nan"),
            "apu_ppt_sd_w": round(ppt["sd"], 3) if ppt else None,
            "apu_samples": ppt["n"] if ppt else 0,
            "bl_min_pct": round(min(self.bls) * 100.0 / bl_max, 1) if self.bls else None,
            "bl_max_pct": round(max(self.bls) * 100.0 / bl_max, 1) if self.bls else None,
            "fan_rpm_mean": round(statistics.mean(self.fans)) if self.fans else None,
            "cpu_busy_pct": round(busy, 1) if busy is not None else None,
            "cpu_busy_peak_pct": round(max(self.busy), 1) if self.busy else None,
            "rapl_pkg_w": rapl_w,
        }


def _check_stop(stop_event: threading.Event) -> None:
    if stop_event.is_set():
        raise KeyboardInterrupt("Aborted by user")


def measure_tic_to_tic(
    min_s: float,
    max_s: float,
    ppt_path: Path | None,
    fan_path: Path | None,
    stop_event: threading.Event,
    *,
    min_mwh: float | None = None,
    bat_dir: Path | None = None,
    bl_dir: Path | None = None,
    proc_root: Path = SYSFS_ROOT,
    rapl_path: Path | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
    edge_timeout_s: float = 15.0,
) -> dict:
    """Wait for an energy_now decrement edge (t0, e0), then sample until the
    window rule (>= min_s, optional >= min_mwh, hard cap max_s) stops on the
    next edge (t1, e1)."""
    bat_dir = BAT_DIR if bat_dir is None else bat_dir
    e_init = read_int(bat_dir / "energy_now")
    wait_start = clock()
    e0 = e_init
    t0 = clock()
    while clock() - wait_start < edge_timeout_s:
        _check_stop(stop_event)
        if read_str(bat_dir / "status") != "Discharging":
            raise RuntimeError("Battery stopped discharging while waiting for edge!")
        cur = read_int(bat_dir / "energy_now")
        if cur is not None and e_init is not None and cur < e_init:
            e0 = cur
            t0 = clock()
            break
        sleep(0.1)

    sampler = StepSampler(ppt_path, fan_path, bl_dir, proc_root, rapl_path)
    sampler.start(t0)
    e_prev = e0
    e1 = e0
    t1 = t0
    edges = 0

    while True:
        _check_stop(stop_event)
        now = clock()
        elapsed = now - t0
        if read_str(bat_dir / "status") != "Discharging":
            raise RuntimeError("Battery stopped discharging during measurement!")
        sampler.maybe_sample(now)

        cur = read_int(bat_dir / "energy_now")
        edge_now = cur is not None and e_prev is not None and cur < e_prev
        if edge_now:
            edges += 1
            e_prev = cur
            e1 = cur
            t1 = now
        de_mwh = ((e0 - e1) / 1000.0) if (e0 is not None and e1 is not None) else 0.0
        if window_should_stop(elapsed, de_mwh, edge_now, min_s, max_s, min_mwh):
            if not edge_now and e1 == e0 and cur is not None:
                e1 = cur
                t1 = now
            break
        sleep(0.1)

    dt_s = max(0.1, t1 - t0)
    de_wh = ((e0 - e1) / 1e6) if (e0 is not None and e1 is not None) else 0.0
    power_w = de_wh / (dt_s / 3600.0)
    m = sampler.finish()
    apu_w = m["apu_ppt_w"]
    return {
        "dt_s": round(dt_s, 2),
        "de_mwh": round(de_wh * 1000.0, 1),
        "edges": edges,
        "budget_met": min_mwh is None or de_wh * 1000.0 >= min_mwh,
        "total_w": round(power_w, 3),
        "non_apu_w": round(power_w - apu_w, 3),
        **m,
    }


def measure_apu_window(
    min_s: float,
    ppt_path: Path | None,
    fan_path: Path | None,
    stop_event: threading.Event,
    *,
    bl_dir: Path | None = None,
    proc_root: Path = SYSFS_ROOT,
    rapl_path: Path | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """Fixed-length window sampling only amdgpu PPT (+ CPU/fan/BL); BAT0 is not touched."""
    t0 = clock()
    sampler = StepSampler(ppt_path, fan_path, bl_dir, proc_root, rapl_path)
    sampler.start(t0)
    now = t0
    while True:
        _check_stop(stop_event)
        now = clock()
        sampler.maybe_sample(now)
        if now - t0 >= min_s:
            break
        sleep(0.1)
    return {"dt_s": round(max(0.1, now - t0), 2), **sampler.finish()}


def create_window_class():
    """Import PySide6 lazily and return the fullscreen solid-color window class."""
    from PySide6.QtCore import Qt, Signal
    from PySide6.QtGui import QColor, QPainter
    from PySide6.QtWidgets import QApplication, QWidget

    class SolidFullscreenWindow(QWidget):
        grayChanged = Signal(int)
        done = Signal()

        def __init__(self, stop_event: threading.Event):
            super().__init__()
            self._stop_event = stop_event
            self._gray = 0
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
            self.setCursor(Qt.CursorShape.BlankCursor)
            self.grayChanged.connect(self._apply_gray)
            self.done.connect(QApplication.quit)

        def _apply_gray(self, gray_pct: int) -> None:
            self._gray = max(0, min(100, int(gray_pct)))
            self.update()

        def paintEvent(self, event) -> None:
            val = round(self._gray * 255 / 100)
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor(val, val, val))

        def keyPressEvent(self, event) -> None:
            if event.key() == Qt.Key.Key_Escape:
                self._stop_event.set()
                QApplication.quit()

    return SolidFullscreenWindow


def parse_modes(spec: str) -> list[tuple[int, str]]:
    modes: list[tuple[int, str]] = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        hz_s, policy = item.split(":", 1)
        policy = policy.strip().lower()
        if policy not in ("never", "automatic", "always"):
            raise ValueError(f"Unsupported VRR policy: {policy!r}")
        modes.append((int(round(float(hz_s))), policy))
    return modes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Precision OLED grayscale + brightness + refresh-rate/VRR benchmark for KDE Wayland"
    )
    parser.add_argument("--brightnesses", default="50,100", help="Comma-separated brightness %% list (default: 50,100)")
    parser.add_argument("--grays", default="0,25,50,75,100", help="Comma-separated gray %% list (default: 0,25,50,75,100)")
    parser.add_argument(
        "--modes",
        default="120:never,120:always,48:never",
        help="Comma-separated HZ:POLICY pairs (default: 120:never,120:always,48:never)",
    )
    parser.add_argument(
        "--min-s",
        type=float,
        default=22.0,
        help="Min tic-to-tic window in seconds; in --apu-only mode the fixed window length (default: 22)",
    )
    parser.add_argument(
        "--max-s",
        type=float,
        default=None,
        help="Hard cap per window in seconds (default: min-s + 25, or 300 with --min-mwh)",
    )
    parser.add_argument(
        "--min-mwh",
        type=float,
        default=None,
        help="Energy-budget window: keep sampling until the BAT0 delta reaches N mWh (battery mode only)",
    )
    parser.add_argument("--settle", type=float, default=4.0, help="Settling time in seconds (default: 4)")
    parser.add_argument("--repeats", type=int, default=1, help="Number of passes over the sweep (default: 1)")
    parser.add_argument(
        "--order",
        choices=("nested", "abba"),
        default="nested",
        help="nested = same order every pass (default); abba = reverse every 2nd pass to cancel drift",
    )
    parser.add_argument(
        "--apu-only",
        action="store_true",
        help="Run on AC: ignore BAT0 and report only amdgpu APU PPT watts (no panel/total power)",
    )
    parser.add_argument(
        "--noisy-cpu-pct",
        type=float,
        default=10.0,
        help="Flag a step noisy if its mean CPU busy %% exceeds max(this, 2x run median) (default: 10)",
    )
    parser.add_argument(
        "--noisy-peak-pct",
        type=float,
        default=50.0,
        help="Flag a step noisy if any 0.5 s CPU busy sample exceeds this %% (default: 50)",
    )
    parser.add_argument("--tag", default="kde", help="Optional tag for output JSON filename (default: kde)")
    parser.add_argument("--out-dir", default=".", help="Directory for output JSON file")
    return parser


def validate_args(args: argparse.Namespace) -> str | None:
    """Return an error message for inconsistent options, else None."""
    if args.min_s <= 0:
        return "--min-s must be > 0"
    if args.repeats < 1:
        return "--repeats must be >= 1"
    if args.min_mwh is not None:
        if args.apu_only:
            return "--min-mwh needs BAT0 energy and cannot be combined with --apu-only"
        if args.min_mwh <= 0:
            return "--min-mwh must be > 0"
    if args.max_s is not None and args.max_s < args.min_s:
        return "--max-s must be >= --min-s"
    return None


def format_row(idx: int, total: int, row: dict, apu_only: bool) -> str:
    head = (
        f"[{idx:2d}/{total}] r{row['repeat'] + 1} Br={row['brightness_pct']:3d}% | Gray={row['gray_pct']:3d}% | "
        f"{row['hz']:5.1f} Hz ({row['vrr_policy']:9s}) | "
    )
    cpu = row.get("cpu_busy_pct")
    tail = (
        f" | BL={row['bl_min_pct']}-{row['bl_max_pct']}% | Fan={row['fan_rpm_mean']} RPM"
        f" | CPU={cpu if cpu is not None else 'n/a'}%"
    )
    if row.get("rapl_pkg_w") is not None:
        tail += f" | RAPL={row['rapl_pkg_w']:.2f} W"
    if apu_only:
        sd = row.get("apu_ppt_sd_w")
        body = f"APU-only={row['apu_ppt_w']:5.2f} W (sd {sd if sd is not None else 'n/a'}, {row['dt_s']:.1f}s)"
    else:
        body = (
            f"Total={row['total_w']:6.2f} W (Δ{row['de_mwh']:.0f} mWh / {row['dt_s']:.1f}s"
            f"{'' if row.get('budget_met', True) else ', budget NOT met'}) | "
            f"APU={row['apu_ppt_w']:5.2f} W | Panel+Rest={row['non_apu_w']:5.2f} W"
        )
    return head + body + tail


def print_repeat_summary(summary: list[dict], apu_only: bool) -> None:
    title = "APU-only (amdgpu PPT, no panel power)" if apu_only else "Total / APU / Panel+Rest"
    print(f"\nPer-step summary over repeats — {title}: mean ± sd (min–max, n)", flush=True)
    for e in summary:
        head = f"  Br={e['brightness_pct']:3d}% Gray={e['gray_pct']:3d}% {e['requested_hz']:3d} Hz {e['requested_vrr']:9s}"
        noisy = f"  [{e['noisy_n']} noisy]" if e["noisy_n"] else ""
        if apu_only:
            print(f"{head} APU={fmt_stat(e['apu_ppt_w'])}{noisy}", flush=True)
        else:
            print(
                f"{head} Total={fmt_stat(e['total_w'])} | APU={fmt_stat(e['apu_ppt_w'])} | "
                f"Panel+Rest={fmt_stat(e['non_apu_w'])}{noisy}",
                flush=True,
            )


def main() -> int:
    args = build_parser().parse_args()
    err = validate_args(args)
    if err:
        print(f"[!] {err}", flush=True)
        return 2

    ppt_path = find_amdgpu_ppt_path()
    if args.apu_only:
        if ppt_path is None:
            print("[!] --apu-only needs amdgpu hwmon power1_average/power1_input, none found.", flush=True)
            return 2
        print(
            "[i] APU-ONLY MODE: BAT0 is not used. Results are amdgpu APU PPT watts only — "
            "they do NOT include panel or total system power.",
            flush=True,
        )
    elif read_str(BAT_DIR / "status") != "Discharging":
        print("[!] Battery is not discharging! Unplug AC power first (or use --apu-only on AC).", flush=True)
        return 2

    orig = query_kscreen()
    brightnesses = [int(x.strip()) for x in args.brightnesses.split(",") if x.strip()]
    grays = [int(x.strip()) for x in args.grays.split(",") if x.strip()]
    modes = parse_modes(args.modes)
    schedule = build_schedule(brightnesses, grays, modes, args.repeats, args.order)
    max_s = args.max_s if args.max_s is not None else default_max_s(args.min_s, args.min_mwh)
    if args.order == "abba" and args.repeats % 2:
        print("[i] --order abba works best with an even --repeats (full drift cancellation).", flush=True)

    for hz, _policy in modes:
        if hz not in orig["rate_to_mode"]:
            avail = sorted(orig["rate_to_mode"])
            print(f"[!] Refresh rate {hz} Hz not available at {orig['resolution']} (available: {avail})", flush=True)
            return 3

    fan_path = find_fan_rpm_path()
    rapl_path = find_rapl_energy_path()
    stop_event = threading.Event()

    from PySide6.QtWidgets import QApplication

    def handle_sig(_signum, _frame):
        stop_event.set()
        QApplication.quit()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
    app = QApplication([sys.argv[0]])
    win = create_window_class()(stop_event)
    win.showFullScreen()

    cookie, inhibit_proc = start_inhibitors()
    results: list[dict] = []
    err_holder: list[BaseException] = []

    def worker():
        try:
            time.sleep(2.0)
            total_steps = len(schedule)
            window_desc = (
                f"APU-only fixed {args.min_s}s windows"
                if args.apu_only
                else f"min_s={args.min_s}s, max_s={max_s}s"
                + (f", min_mwh={args.min_mwh}" if args.min_mwh is not None else "")
            )
            print(
                f"Starting KDE Wayland OLED sweep on {orig['output']} ({orig['resolution']}): "
                f"{total_steps} steps, brightnesses={brightnesses}, grays={grays}, "
                f"modes={modes}, repeats={args.repeats}, order={args.order}, {window_desc}, "
                f"settle={args.settle}s, RAPL={'yes' if rapl_path else 'unavailable'} (press Esc to abort)",
                flush=True,
            )
            last_gray = None
            for idx, step in enumerate(schedule, start=1):
                if stop_event.is_set():
                    raise KeyboardInterrupt("Aborted by user")
                br, g, hz, policy = step["brightness_pct"], step["gray_pct"], step["hz"], step["vrr"]
                if g != last_gray:
                    win.grayChanged.emit(g)
                    last_gray = g
                mode_id, _ = orig["rate_to_mode"][hz]
                apply_display(orig["output"], mode_id, policy, br)
                # Sleep in short increments so Esc aborts quickly.
                end_settle = time.monotonic() + args.settle
                while time.monotonic() < end_settle:
                    if stop_event.is_set():
                        raise KeyboardInterrupt("Aborted by user")
                    time.sleep(0.1)
                actual = query_kscreen()
                if args.apu_only:
                    m = measure_apu_window(args.min_s, ppt_path, fan_path, stop_event, rapl_path=rapl_path)
                else:
                    m = measure_tic_to_tic(
                        args.min_s, max_s, ppt_path, fan_path, stop_event, min_mwh=args.min_mwh, rapl_path=rapl_path
                    )
                row = {
                    "repeat": step["repeat"],
                    "brightness_pct": br,
                    "gray_pct": g,
                    "requested_hz": hz,
                    "requested_vrr": policy,
                    "hz": round(actual["hz"], 2),
                    "vrr_policy": actual["vrr_policy"],
                    **m,
                }
                results.append(row)
                print(format_row(idx, total_steps, row, args.apu_only), flush=True)
        except BaseException as exc:
            err_holder.append(exc)
        finally:
            win.done.emit()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        app.exec()
    finally:
        win.close()
        stop_inhibitors(cookie, inhibit_proc)
        try:
            restore_br = orig["brightness_pct"] if orig["brightness_pct"] is not None else 65
            restore_vrr = orig["vrr_policy"] if orig["vrr_policy"] in ("never", "automatic", "always") else "automatic"
            apply_display(orig["output"], orig["mode_id"], restore_vrr, restore_br)
        except Exception as exc:
            print(f"Warning restoring display settings: {exc}", flush=True)

    noise_thr = flag_noisy_steps(results, args.noisy_cpu_pct, 2.0, args.noisy_peak_pct)
    noisy_rows = [r for r in results if r.get("noisy")]
    if noisy_rows:
        print(
            f"\n[!] {len(noisy_rows)} noisy step(s) (CPU busy > {noise_thr:.1f}% mean or > "
            f"{args.noisy_peak_pct:.0f}% peak): "
            + ", ".join(
                f"Br{r['brightness_pct']}/G{r['gray_pct']}/{r['requested_hz']}Hz-{r['requested_vrr']} r{r['repeat'] + 1}"
                for r in noisy_rows
            ),
            flush=True,
        )
    fields = ("apu_ppt_w", "cpu_busy_pct") if args.apu_only else ("total_w", "apu_ppt_w", "non_apu_w", "cpu_busy_pct")
    repeat_summary = summarize_repeats(results, fields) if results else []
    if args.repeats > 1 and repeat_summary:
        print_repeat_summary(repeat_summary, args.apu_only)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{args.tag}_{ts}" if args.tag else f"_{ts}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = "oled_apu_only_summary" if args.apu_only else "oled_gray_summary"
    out_json = out_dir / f"{prefix}{suffix}.json"
    if results:
        meta = {
            "timestamp": ts,
            "measurement": "apu-only" if args.apu_only else "battery",
            "panel_power_included": not args.apu_only,
            "output": orig["output"],
            "resolution": orig["resolution"],
            "brightnesses": brightnesses,
            "grays": grays,
            "modes": [f"{hz}:{p}" for hz, p in modes],
            "min_s": args.min_s,
            "max_s": None if args.apu_only else max_s,
            "min_mwh": args.min_mwh,
            "settle": args.settle,
            "repeats": args.repeats,
            "order": args.order,
            "rapl_available": rapl_path is not None,
            "noisy_cpu_threshold_pct": round(noise_thr, 1),
            "noisy_peak_pct": args.noisy_peak_pct,
            "completed": not bool(err_holder),
        }
        if args.apu_only:
            meta["note"] = "APU-only: amdgpu PPT (power1_average) on AC; BAT0 not used; no panel power."
        out_json.write_text(json.dumps({
            "meta": meta,
            "results": results,
            "summary": repeat_summary,
        }, indent=2) + "\n")
        print(f"\nSaved {len(results)} rows to: {out_json}", flush=True)

    if err_holder:
        print(f"STOPPED: {err_holder[0]}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
