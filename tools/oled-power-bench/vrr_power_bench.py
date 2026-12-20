#!/usr/bin/env python3
"""
Power benchmark for comparing display refresh rates (120 Hz vs 48 Hz / VRR)
across multiple screen brightness levels on HP OmniBook X Flip (AMD + OLED).

Measures:
  - BAT0/power_now (note: clamped on some HP EC firmware; kept for diagnostics)
  - BAT0/energy_now delta (energy-based average draw over the sample window)
  - amdgpu PPT (APU package power from hwmon)
  - Actual panel backlight value (/sys/class/backlight/amdgpu_bl1/brightness)
"""

import argparse
import csv
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BAT_DIR = Path("/sys/class/power_supply/BAT0")
BL_DIR = Path("/sys/class/backlight/amdgpu_bl1")

os.environ.setdefault("DISPLAY", ":0")
os.environ.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")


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
    """Return (output_name, resolution, current_hz) for eDP."""
    res = subprocess.run(["xrandr", "--query"], capture_output=True, text=True)
    if res.returncode != 0:
        return None, None, None
    out_name = None
    in_edp = False
    for line in res.stdout.splitlines():
        if " connected" in line:
            name = line.split()[0]
            if name.lower().startswith("edp"):
                out_name = name
                in_edp = True
            else:
                in_edp = False
        elif in_edp and "*" in line:
            parts = line.split()
            mode = parts[0]
            for tok in parts[1:]:
                if "*" in tok:
                    hz = float(tok.replace("*", "").replace("+", ""))
                    return out_name, mode, hz
    return out_name, None, None


def set_refresh_rate(output: str, mode: str, hz: float) -> None:
    cmd = ["xrandr", "--output", output, "--mode", mode, "--rate", f"{hz:.2f}"]
    res = subprocess.run(cmd, capture_output=True, text=True)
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
    cur = read_int(BL_DIR / "brightness")
    mx = read_int(BL_DIR / "max_brightness")
    if cur is not None and mx:
        return round(cur * 100 / mx)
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
    if res.returncode == 0:
        return True
    mx = read_int(BL_DIR / "max_brightness")
    if mx:
        try:
            val = max(1, round(mx * pct / 100))
            (BL_DIR / "brightness").write_text(str(val))
            return True
        except Exception:
            pass
    return False


def check_status(ppt_path: Path | None) -> int:
    status = read_str(BAT_DIR / "status")
    power_uw = read_int(BAT_DIR / "power_now")
    energy_uwh = read_int(BAT_DIR / "energy_now")
    ppt_uw = read_int(ppt_path) if ppt_path else None
    bl_cur = read_int(BL_DIR / "brightness")
    bl_max = read_int(BL_DIR / "max_brightness")
    bl_pct = get_brightness_pct()
    out, mode, hz = get_xrandr_info()

    print("=== System Measurement Readiness ===")
    print(f"Battery status   : {status}")
    print(f"BAT0 power_now   : {power_uw / 1e6:.2f} W" if power_uw is not None else "BAT0 power_now   : N/A")
    print(f"BAT0 energy_now  : {energy_uwh / 1e6:.3f} Wh" if energy_uwh is not None else "BAT0 energy_now  : N/A")
    print(f"AMDGPU PPT       : {ppt_uw / 1e6:.2f} W" if ppt_uw is not None else "AMDGPU PPT       : N/A")
    print(f"Backlight        : {bl_cur}/{bl_max} (Cinnamon: {bl_pct}%)")
    print(f"Display (xrandr) : output={out}, mode={mode}, hz={hz}")
    if status != "Discharging":
        print("\n[!] Battery is NOT discharging. Please unplug USB power for accurate BAT0 power measurements.")
        return 2
    if not out:
        print("\n[!] Could not query xrandr display. Make sure DISPLAY/XAUTHORITY are accessible.")
        return 3
    print("\n[OK] Ready to benchmark!")
    return 0


def sample_window(
    duration_s: float,
    interval_s: float,
    ppt_path: Path | None,
    raw_rows: list[dict],
    label: str,
    target_hz: float,
    target_pct: int,
) -> dict:
    t_start = time.monotonic()
    e_start = read_int(BAT_DIR / "energy_now")
    powers_w: list[float] = []
    ppts_w: list[float] = []
    bl_vals: list[int] = []

    while True:
        now = time.monotonic()
        elapsed = now - t_start
        if elapsed >= duration_s:
            break
        status = read_str(BAT_DIR / "status")
        p_uw = read_int(BAT_DIR / "power_now")
        e_uwh = read_int(BAT_DIR / "energy_now")
        ppt_uw = read_int(ppt_path) if ppt_path else None
        bl = read_int(BL_DIR / "brightness")

        if status != "Discharging":
            raise RuntimeError(f"Battery status changed to '{status}' during measurement!")

        p_w = p_uw / 1e6 if p_uw is not None else float("nan")
        ppt_w = ppt_uw / 1e6 if ppt_uw is not None else float("nan")
        if p_uw is not None and p_uw > 0:
            powers_w.append(p_w)
        if ppt_uw is not None:
            ppts_w.append(ppt_w)
        if bl is not None:
            bl_vals.append(bl)

        raw_rows.append(
            {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "label": label,
                "target_hz": target_hz,
                "target_brightness_pct": target_pct,
                "elapsed_s": round(elapsed, 2),
                "bat_power_w": round(p_w, 4),
                "bat_energy_wh": round(e_uwh / 1e6, 5) if e_uwh is not None else "",
                "apu_ppt_w": round(ppt_w, 4),
                "backlight_raw": bl if bl is not None else "",
            }
        )
        time.sleep(interval_s)

    t_end = time.monotonic()
    e_end = read_int(BAT_DIR / "energy_now")
    dt_h = (t_end - t_start) / 3600.0
    energy_draw_w = None
    if e_start is not None and e_end is not None and dt_h > 0:
        energy_draw_w = ((e_start - e_end) / 1e6) / dt_h

    mean_p = statistics.mean(powers_w) if powers_w else float("nan")
    med_p = statistics.median(powers_w) if powers_w else float("nan")
    std_p = statistics.stdev(powers_w) if len(powers_w) > 1 else 0.0
    mean_ppt = statistics.mean(ppts_w) if ppts_w else float("nan")
    bl_max = read_int(BL_DIR / "max_brightness") or 1
    bl_raw = round(statistics.mean(bl_vals)) if bl_vals else 0

    return {
        "label": label,
        "hz": target_hz,
        "brightness_pct": target_pct,
        "backlight_raw": bl_raw,
        "backlight_ratio_pct": round(bl_raw * 100.0 / bl_max, 1),
        "duration_s": round(t_end - t_start, 1),
        "samples": len(powers_w),
        "bat_mean_w": round(mean_p, 3),
        "bat_median_w": round(med_p, 3),
        "bat_std_w": round(std_p, 3),
        "energy_delta_w": round(energy_draw_w, 3) if energy_draw_w is not None else None,
        "apu_ppt_mean_w": round(mean_ppt, 3),
        "non_apu_est_w": round(mean_p - mean_ppt, 3) if powers_w and ppts_w else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="OLED refresh rate & brightness power benchmark")
    parser.add_argument("--check", action="store_true", help="Only check readiness and sensors")
    parser.add_argument(
        "--brightness",
        default="10,30,50,75,100",
        help="Comma-separated brightness percentages (default: 10,30,50,75,100)",
    )
    parser.add_argument(
        "--rates",
        default="120,48",
        help="Comma-separated refresh rates in Hz (default: 120,48)",
    )
    parser.add_argument("--duration", type=float, default=35.0, help="Measurement duration per point in seconds (default: 35)")
    parser.add_argument("--settle", type=float, default=8.0, help="Settling time after switching mode/brightness (default: 8)")
    parser.add_argument("--interval", type=float, default=1.0, help="Sampling interval in seconds (default: 1)")
    parser.add_argument("--repeat-first", action="store_true", help="Repeat the first (brightness, rate) point at the end to check drift")
    parser.add_argument("--pdf", default="", help="Optional PDF path to open fullscreen via xreader during the run")
    parser.add_argument("--tag", default="", help="Optional tag added to output filenames")
    parser.add_argument("--out-dir", default=".", help="Directory for output CSV/JSON files")
    args = parser.parse_args()

    ppt_path = find_amdgpu_ppt_path()
    if args.check:
        return check_status(ppt_path)

    rc = check_status(ppt_path)
    if rc != 0:
        return rc

    output, mode, orig_hz = get_xrandr_info()
    orig_pct = get_brightness_pct()
    brightness_levels = [int(x.strip()) for x in args.brightness.split(",") if x.strip()]
    rates = [float(x.strip()) for x in args.rates.split(",") if x.strip()]

    plan: list[tuple[int, float, str]] = []
    for pct in brightness_levels:
        for hz in rates:
            plan.append((pct, hz, f"b{pct}_{int(hz)}hz"))
    if args.repeat_first and plan:
        pct0, hz0, _ = plan[0]
        plan.append((pct0, hz0, f"b{pct0}_{int(hz0)}hz_repeat"))

    total_est_s = len(plan) * (args.settle + args.duration)
    print(f"\nStarting benchmark: {len(plan)} steps (~{total_est_s/60:.1f} min total).")
    print("Please leave the screen static and avoid interacting during the run.\n")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{args.tag}_{ts}" if args.tag else f"_{ts}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_csv = out_dir / f"vrr_bench_raw{suffix}.csv"
    summary_json = out_dir / f"vrr_bench_summary{suffix}.json"

    raw_rows: list[dict] = []
    summaries: list[dict] = []

    pdf_proc = None
    orig_xreader_sizing = None
    orig_xreader_sidebar = None
    try:
        if args.pdf:
            print(f"Opening fullscreen fit-width PDF: {args.pdf}")
            subprocess.run(["pkill", "-f", f"xreader.*{Path(args.pdf).name}"], capture_output=True)
            r1 = subprocess.run(["gsettings", "get", "org.x.reader.default", "sizing-mode"], capture_output=True, text=True)
            r2 = subprocess.run(["gsettings", "get", "org.x.reader.default", "show-sidebar"], capture_output=True, text=True)
            if r1.returncode == 0:
                orig_xreader_sizing = r1.stdout.strip()
                subprocess.run(["gsettings", "set", "org.x.reader.default", "sizing-mode", "'fit-width'"], capture_output=True)
            if r2.returncode == 0:
                orig_xreader_sidebar = r2.stdout.strip()
                subprocess.run(["gsettings", "set", "org.x.reader.default", "show-sidebar", "false"], capture_output=True)
            pdf_proc = subprocess.Popen(
                ["xreader", "--fullscreen", args.pdf],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(3.0)
        for idx, (pct, hz, label) in enumerate(plan, 1):
            print(f"[{idx}/{len(plan)}] Setting brightness={pct}%, rate={hz:.0f} Hz ... ", end="", flush=True)
            if not set_brightness_pct(pct):
                print("FAILED to set brightness!")
                return 4
            set_refresh_rate(output, mode, hz)
            time.sleep(args.settle)
            _, _, actual_hz = get_xrandr_info()
            print(f"active={actual_hz} Hz, sampling {args.duration:.0f}s ... ", end="", flush=True)
            res = sample_window(args.duration, args.interval, ppt_path, raw_rows, label, actual_hz or hz, pct)
            summaries.append(res)
            print(
                f"BAT={res['bat_mean_w']:.2f}W (med {res['bat_median_w']:.2f}W, ±{res['bat_std_w']:.2f}), "
                f"ΔE={res['energy_delta_w']}W, APU={res['apu_ppt_mean_w']:.2f}W"
            )
    finally:
        if pdf_proc is not None:
            print("\nClosing fullscreen PDF ...")
            pdf_proc.terminate()
            try:
                pdf_proc.wait(timeout=3)
            except Exception:
                pdf_proc.kill()
        if orig_xreader_sizing:
            subprocess.run(["gsettings", "set", "org.x.reader.default", "sizing-mode", orig_xreader_sizing], capture_output=True)
        if orig_xreader_sidebar:
            subprocess.run(["gsettings", "set", "org.x.reader.default", "show-sidebar", orig_xreader_sidebar], capture_output=True)
        print("\nRestoring original display settings ...")
        if orig_hz is not None and output and mode:
            try:
                set_refresh_rate(output, mode, orig_hz)
            except Exception as e:
                print(f"Warning: could not restore refresh rate: {e}")
        if orig_pct is not None:
            set_brightness_pct(orig_pct)

    if raw_rows:
        with raw_csv.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(raw_rows[0].keys()))
            writer.writeheader()
            writer.writerows(raw_rows)
    summary_json.write_text(json.dumps(summaries, indent=2))

    print("\n=== Summary Table ===")
    print("| Brightness | Backlight | Rate | BAT Mean | BAT Median | ΔEnergy | APU PPT | Rest (Panel+Sys) |")
    print("| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for s in summaries:
        de = f"{s['energy_delta_w']:.2f} W" if s["energy_delta_w"] is not None else "N/A"
        rest = f"{s['non_apu_est_w']:.2f} W" if s["non_apu_est_w"] is not None else "N/A"
        print(
            f"| {s['brightness_pct']}% | {s['backlight_ratio_pct']}% | {s['hz']:.0f} Hz "
            f"| {s['bat_mean_w']:.2f} W | {s['bat_median_w']:.2f} W | {de} | {s['apu_ppt_mean_w']:.2f} W | {rest} |"
        )
    print(f"\nSaved raw data to: {raw_csv}")
    print(f"Saved summary to : {summary_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
