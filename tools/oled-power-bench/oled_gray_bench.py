#!/usr/bin/env python3
"""
Precision OLED grayscale + refresh rate power benchmark (120 Hz vs 48 Hz).

Uses a borderless GTK3 fullscreen solid-color window (hidden cursor), inhibits
idle dimming/DPMS, and uses edge-synchronized (tic-to-tic) BAT0/energy_now
sampling to eliminate the 10 mWh quantization error seen in fixed-duration runs.
"""

import argparse
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

os.environ.setdefault("DISPLAY", ":0")
os.environ.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

BAT_DIR = Path("/sys/class/power_supply/BAT0")
BL_DIR = Path("/sys/class/backlight/amdgpu_bl1")


def find_amdgpu_ppt_path() -> Path | None:
    for hwmon in glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*"):
        for name in ("power1_average", "power1_input"):
            p = Path(hwmon) / name
            if p.exists():
                return p
    return None


def read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except Exception:
        return None


def read_str(path: Path) -> str:
    try:
        return path.read_text().strip()
    except Exception:
        return ""


def get_xrandr_info() -> tuple[str | None, str | None, float | None]:
    res = subprocess.run(["xrandr", "--query"], capture_output=True, text=True)
    if res.returncode != 0:
        return None, None, None
    out_name = None
    in_edp = False
    for line in res.stdout.splitlines():
        if " connected" in line:
            name = line.split()[0]
            in_edp = name.lower().startswith("edp")
            if in_edp:
                out_name = name
        elif in_edp and "*" in line:
            parts = line.split()
            mode = parts[0]
            for tok in parts[1:]:
                if "*" in tok:
                    return out_name, mode, float(tok.replace("*", "").replace("+", ""))
    return out_name, None, None


def set_refresh_rate(output: str, mode: str, hz: float) -> None:
    res = subprocess.run(
        ["xrandr", "--output", output, "--mode", mode, "--rate", f"{hz:.2f}"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"xrandr failed: {res.stderr.strip()}")


def get_brightness_pct() -> int | None:
    res = subprocess.run(
        [
            "gdbus", "call", "--session",
            "--dest", "org.cinnamon.SettingsDaemon.Power",
            "--object-path", "/org/cinnamon/SettingsDaemon/Power",
            "--method", "org.cinnamon.SettingsDaemon.Power.Screen.GetPercentage",
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        m = re.search(r"(\d+)", res.stdout)
        if m:
            return int(m.group(1))
    return None


def set_brightness_pct(pct: int) -> bool:
    res = subprocess.run(
        [
            "gdbus", "call", "--session",
            "--dest", "org.cinnamon.SettingsDaemon.Power",
            "--object-path", "/org/cinnamon/SettingsDaemon/Power",
            "--method", "org.cinnamon.SettingsDaemon.Power.Screen.SetPercentage",
            str(int(pct)),
        ],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def measure_tic_to_tic(min_s: float, max_s: float, ppt_path: Path | None) -> dict:
    """Wait for an energy_now decrement edge (t0, e0), then sample until >= min_s and next edge (t1, e1)."""
    e_init = read_int(BAT_DIR / "energy_now")
    wait_start = time.monotonic()
    e0 = e_init
    t0 = time.monotonic()
    while time.monotonic() - wait_start < 15.0:
        cur = read_int(BAT_DIR / "energy_now")
        if cur is not None and e_init is not None and cur < e_init:
            e0 = cur
            t0 = time.monotonic()
            break
        time.sleep(0.1)

    ppts: list[float] = []
    bls: list[int] = []
    last_ppt_t = 0.0
    last_poke_t = 0.0
    e_prev = e0
    e1 = e0
    t1 = t0
    edges = 0

    while True:
        now = time.monotonic()
        elapsed = now - t0
        if read_str(BAT_DIR / "status") != "Discharging":
            raise RuntimeError("Battery stopped discharging during measurement!")

        # Keep screen awake (prevent Cinnamon idle dim / DPMS)
        if now - last_poke_t >= 8.0:
            subprocess.run(["xset", "s", "reset"], capture_output=True)
            last_poke_t = now

        if ppt_path and (now - last_ppt_t >= 0.5):
            v = read_int(ppt_path)
            if v is not None:
                ppts.append(v / 1e6)
            bl = read_int(BL_DIR / "brightness")
            if bl is not None:
                bls.append(bl)
            last_ppt_t = now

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
    return {
        "dt_s": round(dt_s, 2),
        "de_mwh": round(de_wh * 1000.0, 1),
        "edges": edges,
        "total_w": round(power_w, 3),
        "apu_ppt_w": round(apu_w, 3),
        "non_apu_w": round(power_w - apu_w, 3),
        "bl_min_pct": bl_min_pct,
    }


class SolidFullscreenWindow(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_decorated(False)
        self.set_keep_above(True)
        self.fullscreen()
        self.rgb = (0.0, 0.0, 0.0)
        self.area = Gtk.DrawingArea()
        self.area.connect("draw", self.on_draw)
        self.add(self.area)
        self.connect("realize", self.on_realize)
        self.show_all()

    def on_realize(self, widget):
        display = Gdk.Display.get_default()
        blank = Gdk.Cursor.new_for_display(display, Gdk.CursorType.BLANK_CURSOR)
        if self.get_window():
            self.get_window().set_cursor(blank)

    def set_gray(self, level_0_to_1: float):
        self.rgb = (level_0_to_1, level_0_to_1, level_0_to_1)
        self.area.queue_draw()

    def on_draw(self, widget, cr):
        cr.set_source_rgb(*self.rgb)
        cr.paint()
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Precision OLED grayscale + refresh rate benchmark")
    parser.add_argument("--brightness", type=int, default=100, help="Fixed brightness %% (default: 100)")
    parser.add_argument("--grays", default="0,25,50,75,100", help="Comma-separated gray levels in %% (default: 0,25,50,75,100)")
    parser.add_argument("--rates", default="120,48", help="Comma-separated refresh rates in Hz, or 'current' to keep active rate")
    parser.add_argument("--min-s", type=float, default=22.0, help="Min tic-to-tic window in seconds (default: 22)")
    parser.add_argument("--settle", type=float, default=4.0, help="Settling time in seconds (default: 4)")
    parser.add_argument("--restore-hz", type=float, default=0.0, help="Refresh rate to restore at end (0 = restore original)")
    parser.add_argument("--tag", default="", help="Optional tag for output JSON filename")
    parser.add_argument("--out-dir", default=".", help="Directory for output JSON file (default: current directory)")
    args = parser.parse_args()

    if read_str(BAT_DIR / "status") != "Discharging":
        print("[!] Battery is not discharging!", flush=True)
        return 2

    output, mode, orig_hz = get_xrandr_info()
    orig_pct = get_brightness_pct()
    ppt_path = find_amdgpu_ppt_path()
    if not output or not mode:
        print("[!] Could not query xrandr eDP!", flush=True)
        return 3

    grays = [int(x.strip()) for x in args.grays.split(",") if x.strip()]
    keep_current = args.rates.strip().lower() == "current"
    rates = [orig_hz] if keep_current else [float(x.strip()) for x in args.rates.split(",") if x.strip()]

    # Inhibit idle dimming / DPMS via Cinnamon SessionManager + xset
    inhibit_cookie = None
    inh = subprocess.run(
        [
            "gdbus", "call", "--session",
            "--dest", "org.gnome.SessionManager",
            "--object-path", "/org/gnome/SessionManager",
            "--method", "org.gnome.SessionManager.Inhibit",
            "oled_gray_bench", "0", "OLED power benchmark", "8",
        ],
        capture_output=True,
        text=True,
    )
    if inh.returncode == 0:
        m_c = re.search(r"(\d+)", inh.stdout)
        if m_c:
            inhibit_cookie = m_c.group(1)
    subprocess.run(["xset", "s", "off", "-dpms"], capture_output=True)

    win = SolidFullscreenWindow()
    results: list[dict] = []
    err_holder: list[Exception] = []

    def worker():
        try:
            time.sleep(1.5)
            set_brightness_pct(args.brightness)
            time.sleep(1.0)
            total_steps = len(grays) * len(rates)
            idx = 0
            print(f"Starting precision grayscale sweep at {args.brightness}% brightness ({total_steps} steps, rates={rates}, tic-to-tic >= {args.min_s}s) ...", flush=True)
            for g in grays:
                GLib.idle_add(win.set_gray, g / 100.0)
                for hz in rates:
                    idx += 1
                    if not keep_current:
                        set_refresh_rate(output, mode, hz)
                    set_brightness_pct(args.brightness)
                    time.sleep(args.settle)
                    _, _, actual_hz = get_xrandr_info()
                    m = measure_tic_to_tic(args.min_s, args.min_s + 25.0, ppt_path)
                    row = {
                        "gray_pct": g,
                        "brightness_pct": args.brightness,
                        "hz": actual_hz or hz,
                        **m,
                    }
                    results.append(row)
                    print(
                        f"[{idx}/{total_steps}] Gray={g:3d}% | {row['hz']:5.1f} Hz | "
                        f"Total={row['total_w']:6.2f} W (Δ{row['de_mwh']:.0f} mWh / {row['dt_s']:.1f}s) | "
                        f"APU={row['apu_ppt_w']:5.2f} W | Panel+Rest={row['non_apu_w']:5.2f} W | BL_min={row['bl_min_pct']}%",
                        flush=True,
                    )
        except Exception as e:
            err_holder.append(e)
        finally:
            GLib.idle_add(Gtk.main_quit)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        Gtk.main()
    finally:
        win.destroy()
        subprocess.run(["xset", "s", "on", "+dpms"], capture_output=True)
        if inhibit_cookie:
            subprocess.run(
                [
                    "gdbus", "call", "--session",
                    "--dest", "org.gnome.SessionManager",
                    "--object-path", "/org/gnome/SessionManager",
                    "--method", "org.gnome.SessionManager.Uninhibit",
                    inhibit_cookie,
                ],
                capture_output=True,
            )
        target_restore = args.restore_hz if args.restore_hz > 0 else orig_hz
        if not keep_current and target_restore:
            try:
                set_refresh_rate(output, mode, target_restore)
            except Exception as e:
                print(f"Warning restoring hz: {e}", flush=True)
        if orig_pct is not None:
            set_brightness_pct(orig_pct)

    if err_holder:
        print(f"ERROR: {err_holder[0]}", flush=True)
        return 1

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{args.tag}_{ts}" if args.tag else f"_{ts}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / f"oled_gray_summary{suffix}.json"
    out_json.write_text(json.dumps(results, indent=2))
    print(f"\nSaved summary to: {out_json}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
