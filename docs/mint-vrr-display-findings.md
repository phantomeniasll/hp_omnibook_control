# HP OmniBook X Flip 16 OLED — VRR, Refresh Rate, PSR & Power Findings

## 1. Test System

- **Laptop:** HP OmniBook X Flip 16-ar0xxx
- **APU / GPU:** AMD Ryzen AI 7 350 w/ Radeon 860M (`krackan1`, RDNA 3.5)
- **Display:** Samsung 16" OLED (`SDC 0x41ba`), `2880×1800`
  - **EDID VRR range:** `48–120 Hz` (constant horizontal frequency `218.9 kHz`, pixel clock `652.27 MHz`, variable vertical blanking `vtot = 1824..4560`)
  - **Native fixed EDID modes:** `2880×1800 @ 120.0 Hz` and `2880×1800 @ 48.0 Hz`
- **OS / Session:** Linux Mint 22.3 (Zena), Kernel `7.0.0-44-generic`, X11 + Cinnamon (`Muffin`), `xf86-video-amdgpu`
- **Battery:** `BAT0`, `66.51 Wh` full capacity

---

## 2. Critical Measurement Findings

1. **`BAT0/power_now` is broken / clamped on this EC:**
   - While discharging, `/sys/class/power_supply/BAT0/power_now` stays frozen around **6.37–6.43 W** (±0.01 W) regardless of brightness (10–100%), refresh rate (48 vs. 120 Hz), or screen content (black vs. full white).
   - **Rule:** Never use `BAT0/power_now` for power benchmarking on this laptop.
2. **USB connected with charging disabled (`Not charging`):**
   - `BAT0/power_now` reports `0` and the system runs on USB bypass. Benchmarks must be run unplugged (`BAT0/status == Discharging`).
3. **Accurate measurement method:**
   - Use **`BAT0/energy_now`** (10 mWh quantization steps) with **edge-synchronized (tic-to-tic)** sampling (`>= 22 s` between exact 10 mWh decrement edges) to eliminate quantization error.
   - Pair with **`amdgpu` hwmon `power1_average` (APU PPT)** to cleanly separate APU/display-engine draw from OLED panel + board draw.
   - Inhibit Cinnamon idle dimming / DPMS (`org.gnome.SessionManager.Inhibit` + `xset s off -dpms`) and log `BL_min` to guarantee the panel stays at 100 % brightness throughout the run.

---

## 3. PSR (Panel Self Refresh) Status

- Kernel boot log (`dmesg`):
  ```text
  amdgpu 0000:63:00.0: [drm] eDP-1: PSR support 1, DC PSR ver 0, sink PSR ver 4 DPCD caps 0x3a su_y_granularity 4
  ```
- Debugfs (`/sys/kernel/debug/dri/1/eDP-1/psr_state` & `psr_capability`):
  - `Sink support: yes [0x04]` (panel supports up to PSR2 / Selective Update)
  - `Driver support: yes` (`dcfeaturemask = 2`)
  - **`psr_state = 0`** → PSR is **not entering self-refresh** in normal X11 desktop operation, which helps explain the ~4.4–5.9 W APU idle draw at 120 Hz.

---

## 4. Benchmark Results

Benchmark scripts are located in [`tools/oled-power-bench/`](../tools/oled-power-bench/).

### 4.1 Dark Desktop — Brightness Sweep (120 Hz vs. 48 Hz)
*Script: `tools/oled-power-bench/vrr_power_bench.py`, 35 s/point + 8 s settle, unplugged, static dark desktop.*

| Brightness | 120 Hz (`ΔEnergy`) | 48 Hz (`ΔEnergy`) | **Total Savings** | 120 Hz (`APU PPT`) | 48 Hz (`APU PPT`) | **APU Savings** |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 % | 12.32 W *(repeat: 11.29 W)* | 10.26 W | **−2.06 W** | 5.96 W *(repeat: 5.78 W)* | 4.44 W | **−1.52 W** |
| 30 % | 11.29 W | 9.24 W | **−2.05 W** | 5.89 W | 4.34 W | **−1.55 W** |
| 50 % | 11.29 W | 9.24 W | **−2.05 W** | 5.81 W | 4.41 W | **−1.40 W** |
| 75 % | 12.31 W | 10.26 W | **−2.05 W** | 5.85 W | 4.47 W | **−1.38 W** |
| 100 % | 12.31 W | 10.26 W | **−2.05 W** | 5.86 W | 4.40 W | **−1.46 W** |
| **Mean** | **11.90 W** | **9.85 W** | **−2.05 W (−17.2 %)** | **5.87 W** | **4.41 W** | **−1.46 W (−24.9 %)** |

### 4.2 Fullscreen White PDF — Brightness Sweep (120 Hz vs. 48 Hz)
*Script: `tools/oled-power-bench/vrr_power_bench.py --pdf <white.pdf>`, 20 s/point + 5 s settle (`ΔEnergy` quantization = ±1.80 W).*

- Total draw scaled from **~7.18 W (10 %)** to **~16.17 W (100 %)** (~**+9 W** pure OLED brightness scaling on full white).
- APU PPT (30–100 %): **4.57 W (120 Hz)** vs. **3.75 W (48 Hz)** → consistent **−0.82 W (−18 %)** APU savings.
- Fullscreen `xreader` had ~1.3 W lower baseline APU draw than the composited desktop (`4.57 W` vs. `5.87 W` at 120 Hz).

### 4.3 Precision Grayscale Sweep at 100 % Brightness (Paired Same-Session A/B)
*Script: `tools/oled-power-bench/oled_gray_bench.py`, borderless GTK3 fullscreen solid color, hidden cursor, tic-to-tic `>= 22 s`.*

| Gray Level (100 % Br.) | 120 Hz Total | 48 Hz Total | **Total Savings** | 120 Hz APU | 48 Hz APU | **APU Savings** | Panel+Rest (120 / 48 Hz) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 % (`#000000`) | 9.76 W | 8.13 W | **−1.63 W** | 4.93 W | 3.70 W | **−1.23 W** | 4.83 / 4.42 W |
| 25 % (`#404040`) | 9.76 W | 8.94 W | **−0.82 W** | 4.81 W | 3.67 W | **−1.14 W** | 4.95 / 5.27 W |
| 50 % (`#808080`) | 10.89 W | 9.33 W | **−1.56 W** | 4.83 W | 3.70 W | **−1.13 W** | 6.06 / 5.63 W |
| 75 % (`#BFBFBF`) | 14.64 W | 11.45 W | **−3.19 W** | 4.86 W | 3.69 W | **−1.17 W** | 9.78 / 7.75 W |
| 100 % (`#FFFFFF`) | 16.26 W | 14.63 W | **−1.63 W** | 4.79 W | 3.63 W | **−1.16 W** | 11.47 / 11.01 W |
| **Mean** | **12.26 W** | **10.50 W** | **−1.76 W (−14.4 %)** | **4.84 W** | **3.68 W** | **−1.17 W (−24.1 %)** | — |

---

## 5. Forcing VRR on X11 + Cinnamon (`Muffin`)

By default, two layers block desktop VRR on Linux Mint / X11 / Cinnamon:
1. Xorg `xf86-video-amdgpu` defaults to `VariableRefresh: disabled`.
2. Mesa's `/usr/share/drirc.d/00-mesa-defaults.conf` explicitly denylists `cinnamon` and `muffin` with `<option name="adaptive_sync" value="false" />`.

### Clean 3-Run Verification (`BL_min = 100.0 %`, Idle-Inhibited)

After enabling `Option "VariableRefresh" "true"` in `/etc/X11/xorg.conf.d/20-amdgpu-vrr.conf` and overriding Mesa's denylist for `cinnamon` and `muffin` in `~/.drirc` via `app/display-vrr`, we verified `VariableRefresh: enabled`, `vrr_capable: 1`, and `/sys/kernel/debug/dri/1/eDP-1/vrr_range` (`Min: 48`, `Max: 120`).

With `org.gnome.SessionManager.Inhibit` + `xset s off -dpms` active (`BL_min = 100.0 %` verified on every step), we ran three clean grayscale sweeps:

| Gray Level (`BL_min = 100%`) | Run 1: 120 Hz Forced VRR | Run 3: 120 Hz (VRR off) | Run 2: Fixed 48 Hz |
| ---: | ---: | ---: | ---: |
| 0 % (`#000000`) | 8.58 W (APU 4.89 W) | 8.94 W (APU 4.41 W) | *11.37 W (BG spike: APU 6.62 W)* |
| 25 % (`#404040`) | 9.75 W (APU 4.84 W) | 9.76 W (APU 4.33 W) | **9.32 W** (APU 4.53 W) |
| 50 % (`#808080`) | 11.37 W (APU 4.80 W) | 10.02 W (APU 4.40 W) | **9.74 W** (APU 4.52 W) |
| 75 % (`#BFBFBF`) | 12.98 W (APU 4.79 W) | 12.44 W (APU 4.34 W) | **11.37 W** (APU 4.55 W) |
| 100 % (`#FFFFFF`) | 16.36 W (APU 4.78 W) | **15.55 W** (APU 4.42 W) | 16.23 W (APU 4.54 W) |
| **Mean (25–100 %)** | **12.62 W (APU 4.80 W)** | **11.94 W (APU 4.37 W)** | **11.67 W (APU 4.54 W)** |

---

## 6. Final Conclusions

- **Forced VRR on X11 + Cinnamon does NOT save power:** Once idle dimming was eliminated (`BL_min = 100 %`), `120 Hz Forced VRR` drew **more** power than `Fixed 120 Hz (VRR off)` (**12.62 W vs. 11.94 W**, APU **4.80 W vs. 4.37 W**) while feeling slightly less smooth on the desktop.
- **Fixed 48 Hz is the only reliable refresh-rate battery saver on X11 + Cinnamon:** Lowest total draw in the clean sweep (**11.67 W**), and **−1.5 to −2.0 W** (~14–17 %) savings in paired same-session A/B tests — instant via `xrandr`, no relogin required, and zero VRR flicker or frame-pacing stutter.
- **OLED brightness & dark mode are the dominant battery levers:** At 100 % brightness, pure white draws **+6.5 W** more than black (following a ~2.2 gamma curve: 0 % and 25 % gray draw nearly the same power; draw rises steeply above 50 % gray). On full white, scaling brightness from 10 % to 100 % adds **~+9 W**.
