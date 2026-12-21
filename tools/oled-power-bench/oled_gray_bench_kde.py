#!/usr/bin/env python3
"""
Precision OLED grayscale + brightness + refresh-rate / VRR power benchmark
for KDE Plasma 6 (Wayland).

Uses a borderless PySide6 fullscreen solid-color window (hidden cursor),
kscreen-doctor for atomic refresh-rate / Adaptive Sync / brightness switching,
KDE ScreenSaver + systemd-inhibit to block dimming/DPMS/sleep, and
edge-synchronized (tic-to-tic) BAT0/energy_now sampling to eliminate the
10 mWh quantization error seen in fixed-duration runs.

With --apu-only the benchmark runs plugged in: BAT0 is never read, each step
is a fixed --min-s window, and only the amdgpu hwmon APU power is reported.
That excludes the panel, so it shows APU-side effects (refresh rate, VRR,
compositing), not OLED panel power.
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

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication, QWidget

BAT_DIR = Path("/sys/class/power_supply/BAT0")
BL_DIR = Path("/sys/class/backlight/amdgpu_bl1")
KSCREEN_VRR_MAP = {0: "never", 1: "always", 2: "automatic"}


def kscreen_env() -> dict[str, str]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "wayland"
    return env


def find_amdgpu_ppt_path() -> Path | None:
    for hwmon in sorted(glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*")):
        for name in ("power1_average", "power1_input"):
            p = Path(hwmon) / name
            if p.exists():
                return p
    return None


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


def measure_tic_to_tic(
    min_s: float,
    max_s: float,
    ppt_path: Path | None,
    fan_path: Path | None,
    stop_event: threading.Event,
) -> dict:
    """Wait for an energy_now decrement edge (t0, e0), then sample until >= min_s and next edge (t1, e1)."""
    e_init = read_int(BAT_DIR / "energy_now")
    wait_start = time.monotonic()
    e0 = e_init
    t0 = time.monotonic()
    while time.monotonic() - wait_start < 15.0:
        if stop_event.is_set():
            raise KeyboardInterrupt("Aborted by user")
        if read_str(BAT_DIR / "status") != "Discharging":
            raise RuntimeError("Battery stopped discharging while waiting for edge!")
        cur = read_int(BAT_DIR / "energy_now")
        if cur is not None and e_init is not None and cur < e_init:
            e0 = cur
            t0 = time.monotonic()
            break
        time.sleep(0.1)

    ppts: list[float] = []
    bls: list[int] = []
    fans: list[int] = []
    last_sample_t = 0.0
    e_prev = e0
    e1 = e0
    t1 = t0
    edges = 0

    while True:
        if stop_event.is_set():
            raise KeyboardInterrupt("Aborted by user")
        now = time.monotonic()
        elapsed = now - t0
        if read_str(BAT_DIR / "status") != "Discharging":
            raise RuntimeError("Battery stopped discharging during measurement!")

        if now - last_sample_t >= 0.5:
            v = read_int(ppt_path)
            if v is not None:
                ppts.append(v / 1e6)
            bl = read_int(BL_DIR / "brightness")
            if bl is not None:
                bls.append(bl)
            rpm = read_int(fan_path)
            if rpm is not None:
                fans.append(rpm)
            last_sample_t = now

        cur = read_int(BAT_DIR / "energy_now")
        if cur is not None and cur < e_prev:
            edges += 1
            e_prev = cur
            e1 = cur
            t1 = now
            if elapsed >= min_s:
                break

        if elapsed >= max_s:
            if e1 == e0 and cur is not None:
                e1 = cur
                t1 = now
            break
        time.sleep(0.1)

    dt_s = max(0.1, t1 - t0)
    de_wh = (e0 - e1) / 1e6
    power_w = de_wh / (dt_s / 3600.0)
    apu_w = statistics.mean(ppts) if ppts else float("nan")
    bl_max = read_int(BL_DIR / "max_brightness") or 1
    bl_min_pct = round(min(bls) * 100.0 / bl_max, 1) if bls else None
    bl_max_pct = round(max(bls) * 100.0 / bl_max, 1) if bls else None
    fan_mean = round(statistics.mean(fans)) if fans else None
    return {
        "dt_s": round(dt_s, 2),
        "de_mwh": round(de_wh * 1000.0, 1),
        "edges": edges,
        "total_w": round(power_w, 3),
        "apu_ppt_w": round(apu_w, 3),
        "non_apu_w": round(power_w - apu_w, 3),
        "bl_min_pct": bl_min_pct,
        "bl_max_pct": bl_max_pct,
        "fan_rpm_mean": fan_mean,
    }


def measure_apu_window(
    window_s: float,
    ppt_path: Path,
    fan_path: Path | None,
    stop_event: threading.Event,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """Sample APU power, backlight and fan every 0.5 s for window_s seconds. Never reads BAT0."""
    ppts: list[float] = []
    bls: list[int] = []
    fans: list[int] = []
    t0 = clock()
    last_sample_t = None
    now = t0
    while True:
        if stop_event.is_set():
            raise KeyboardInterrupt("Aborted by user")
        now = clock()
        if last_sample_t is None or now - last_sample_t >= 0.5:
            v = read_int(ppt_path)
            if v is not None:
                ppts.append(v / 1e6)
            bl = read_int(BL_DIR / "brightness")
            if bl is not None:
                bls.append(bl)
            rpm = read_int(fan_path)
            if rpm is not None:
                fans.append(rpm)
            last_sample_t = now
        if now - t0 >= window_s:
            break
        sleep(0.1)

    bl_max = read_int(BL_DIR / "max_brightness") or 1
    return {
        "dt_s": round(now - t0, 2),
        "apu_samples": len(ppts),
        "apu_ppt_w": round(statistics.mean(ppts), 3) if ppts else float("nan"),
        "bl_min_pct": round(min(bls) * 100.0 / bl_max, 1) if bls else None,
        "bl_max_pct": round(max(bls) * 100.0 / bl_max, 1) if bls else None,
        "fan_rpm_mean": round(statistics.mean(fans)) if fans else None,
    }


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


def main() -> int:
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
        help="Min tic-to-tic window in seconds; the fixed window length with --apu-only (default: 22)",
    )
    parser.add_argument("--settle", type=float, default=4.0, help="Settling time in seconds (default: 4)")
    parser.add_argument("--tag", default="kde", help="Optional tag for output JSON filename (default: kde)")
    parser.add_argument("--out-dir", default=".", help="Directory for output JSON file")
    parser.add_argument(
        "--apu-only",
        action="store_true",
        help="Run plugged in: skip BAT0 and report only amdgpu APU power per step (no panel or total power)",
    )
    args = parser.parse_args()

    ppt_path = find_amdgpu_ppt_path()
    if args.apu_only:
        if ppt_path is None:
            print("[!] --apu-only needs amdgpu hwmon power1_average or power1_input; none found.", flush=True)
            return 2
        print("[i] APU-only mode: BAT0 is not read. Watts are amdgpu APU power only, without the panel.", flush=True)
    elif read_str(BAT_DIR / "status") != "Discharging":
        print("[!] Battery is not discharging! Unplug AC power first, or use --apu-only.", flush=True)
        return 2

    orig = query_kscreen()
    brightnesses = [int(x.strip()) for x in args.brightnesses.split(",") if x.strip()]
    grays = [int(x.strip()) for x in args.grays.split(",") if x.strip()]
    modes = parse_modes(args.modes)

    for hz, _policy in modes:
        if hz not in orig["rate_to_mode"]:
            avail = sorted(orig["rate_to_mode"])
            print(f"[!] Refresh rate {hz} Hz not available at {orig['resolution']} (available: {avail})", flush=True)
            return 3

    fan_path = find_fan_rpm_path()
    stop_event = threading.Event()

    def handle_sig(_signum, _frame):
        stop_event.set()
        QApplication.quit()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
    app = QApplication([sys.argv[0]])
    win = SolidFullscreenWindow(stop_event)
    win.showFullScreen()

    cookie, inhibit_proc = start_inhibitors()
    results: list[dict] = []
    err_holder: list[BaseException] = []

    def worker():
        try:
            time.sleep(2.0)
            total_steps = len(brightnesses) * len(grays) * len(modes)
            idx = 0
            print(
                f"Starting KDE Wayland OLED sweep on {orig['output']} ({orig['resolution']}): "
                f"{total_steps} steps, brightnesses={brightnesses}, grays={grays}, "
                f"modes={modes}, min_s={args.min_s}s, settle={args.settle}s"
                f"{', APU only' if args.apu_only else ''} (press Esc to abort)",
                flush=True,
            )
            for br in brightnesses:
                for g in grays:
                    win.grayChanged.emit(g)
                    for hz, policy in modes:
                        if stop_event.is_set():
                            raise KeyboardInterrupt("Aborted by user")
                        idx += 1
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
                            m = measure_apu_window(args.min_s, ppt_path, fan_path, stop_event)
                        else:
                            m = measure_tic_to_tic(args.min_s, args.min_s + 25.0, ppt_path, fan_path, stop_event)
                        row = {
                            "brightness_pct": br,
                            "gray_pct": g,
                            "requested_hz": hz,
                            "requested_vrr": policy,
                            "hz": round(actual["hz"], 2),
                            "vrr_policy": actual["vrr_policy"],
                            **m,
                        }
                        results.append(row)
                        if args.apu_only:
                            power = (
                                f"APU={row['apu_ppt_w']:5.2f} W "
                                f"({row['apu_samples']} samples / {row['dt_s']:.1f}s) | "
                            )
                        else:
                            power = (
                                f"Total={row['total_w']:6.2f} W (Δ{row['de_mwh']:.0f} mWh / {row['dt_s']:.1f}s) | "
                                f"APU={row['apu_ppt_w']:5.2f} W | Panel+Rest={row['non_apu_w']:5.2f} W | "
                            )
                        print(
                            f"[{idx:2d}/{total_steps}] Br={br:3d}% | Gray={g:3d}% | "
                            f"{row['hz']:5.1f} Hz ({row['vrr_policy']:9s}) | {power}"
                            f"BL={row['bl_min_pct']}-{row['bl_max_pct']}% | Fan={row['fan_rpm_mean']} RPM",
                            flush=True,
                        )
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

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{args.tag}_{ts}" if args.tag else f"_{ts}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = "oled_apu_only_summary" if args.apu_only else "oled_gray_summary"
    out_json = out_dir / f"{prefix}{suffix}.json"
    if results:
        out_json.write_text(json.dumps({
            "meta": {
                "timestamp": ts,
                "output": orig["output"],
                "resolution": orig["resolution"],
                "brightnesses": brightnesses,
                "grays": grays,
                "modes": [f"{hz}:{p}" for hz, p in modes],
                "min_s": args.min_s,
                "settle": args.settle,
                "measurement": "apu-only" if args.apu_only else "battery",
                "completed": not bool(err_holder),
            },
            "results": results,
        }, indent=2) + "\n")
        print(f"\nSaved {len(results)} rows to: {out_json}", flush=True)

    if err_holder:
        print(f"STOPPED: {err_holder[0]}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
