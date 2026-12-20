# HP OmniBook X Flip 16 OLED — KDE Plasma 6 (Wayland) VRR, Refresh Rate & PSR Power Findings

Companion to [`docs/mint-vrr-display-findings.md`](mint-vrr-display-findings.md), measured on **NixOS + KDE Plasma 6 (Wayland)** using [`tools/oled-power-bench/oled_gray_bench_kde.py`](../tools/oled-power-bench/oled_gray_bench_kde.py).

## 1. Test System & Method

- **Laptop:** HP OmniBook X Flip 16-ar0xxx (board `8DA8`)
- **APU / GPU:** AMD Ryzen AI 7 350 w/ Radeon 860M (`krackan1`, RDNA 3.5, DCN 3.5)
- **Display:** Samsung 16" OLED (`SDC 0x41ba`), `2880×1800`
  - **EDID native modes:** `120.0 Hz` (`vtot = 1824`) and `48.0 Hz` (`vtot = 4560`), fixed pixel clock `652.27 MHz` (`H = 218.9 kHz`), VRR range `48–120 Hz`
- **OS / Session:** NixOS, Linux `7.3.7`, KDE Plasma 6.8.3 (Wayland / KWin)
- **Measurement method:** Borderless fullscreen solid-color PySide6 window (hidden cursor), `kscreen-doctor` atomic mode/VRR/brightness switching, `org.freedesktop.ScreenSaver.Inhibit` + `systemd-inhibit` (no idle dimming), edge-synchronized (tic-to-tic) `BAT0/energy_now` sampling (`>= 22 s` or `>= 30 s` windows, `4 s` settle), paired with `amdgpu` hwmon `power1_average` (APU PPT), `amdgpu_bl1/brightness` min/max verification, and fan RPM logging.
  - Across all 48 recorded steps below, **fan speed stayed at `0 RPM`** and **backlight stayed locked at `50.0%` or `100.0%`** with zero dimming.

---

## 2. Full 30-Step Grayscale × Brightness × Mode Sweep (`dcfeaturemask=0x2`, default)

*Script: `oled_gray_bench_kde.py --brightnesses 50,100 --grays 0,25,50,75,100 --modes 120:never,120:always,48:never --min-s 22 --settle 4`.*

### 2.1 50% Brightness

| Gray Level | 120 Hz · VRR Off | 120 Hz · VRR Always | 48 Hz · VRR Off | **48 Hz vs. 120 Hz Off** |
| ---: | ---: | ---: | ---: | ---: |
| 0 % (`#000000`) | 5.93 W *(APU 2.44 W)* | 7.40 W *(APU 3.02 W)* | **4.43 W** *(APU 2.21 W)* | **−1.50 W** |
| 25 % (`#404040`) | 5.93 W *(APU 2.35 W)* | 5.92 W *(APU 2.89 W)* | **4.43 W** *(APU 2.16 W)* | **−1.50 W** |
| 50 % (`#808080`) | 6.47 W *(APU 2.35 W)* | 6.46 W *(APU 2.92 W)* | **4.43 W** *(APU 2.18 W)* | **−2.04 W** |
| 75 % (`#BFBFBF`) | 6.47 W *(APU 2.34 W)* | 6.84 W *(APU 2.88 W)* | **4.83 W** *(APU 2.16 W)* | **−1.64 W** |
| 100 % (`#FFFFFF`) | 8.09 W *(APU 2.35 W)* | 8.08 W *(APU 2.87 W)* | **5.91 W** *(APU 2.17 W)* | **−2.18 W** |
| **Mean** | **6.58 W** *(APU 2.37 W, Panel+Rest 4.22 W)* | **6.94 W** *(APU 2.92 W, Panel+Rest 4.03 W)* | **4.81 W** *(APU 2.18 W, Panel+Rest 2.63 W)* | **−1.77 W (−26.9 %)** |

### 2.2 100% Brightness

| Gray Level | 120 Hz · VRR Off | 120 Hz · VRR Always | 48 Hz · VRR Off | **48 Hz vs. 120 Hz Off** |
| ---: | ---: | ---: | ---: | ---: |
| 0 % (`#000000`) | 6.47 W *(APU 2.61 W)* | 5.92 W *(APU 2.85 W)* | **4.43 W** *(APU 2.19 W)* | **−2.04 W** |
| 25 % (`#404040`) | 6.47 W *(APU 2.37 W)* | 5.92 W *(APU 2.89 W)* | **4.43 W** *(APU 2.21 W)* | **−2.04 W** |
| 50 % (`#808080`) | 7.42 W *(APU 2.32 W)* | 6.83 W *(APU 2.90 W)* | **5.25 W** *(APU 2.17 W)* | **−2.17 W** |
| 75 % (`#BFBFBF`) | 8.55 W *(APU 2.31 W)* | 8.53 W *(APU 2.86 W)* | **7.09 W** *(APU 2.14 W)* | **−1.46 W** |
| 100 % (`#FFFFFF`) | 11.33 W *(APU 2.28 W)* | 11.86 W *(APU 2.92 W)* | **10.33 W** *(APU 2.16 W)* | **−1.00 W** |
| **Mean** | **8.05 W** *(APU 2.37 W, Panel+Rest 5.67 W)* | **7.81 W** *(APU 2.88 W, Panel+Rest 4.93 W)* | **6.30 W** *(APU 2.18 W, Panel+Rest 4.13 W)* | **−1.75 W (−21.7 %)** |

---

## 3. Why VRR Always Does Not Beat Fixed 48 Hz

Splitting each step into `APU PPT` (`amdgpu` hwmon) and `Panel+Rest` (`Total − APU`) shows the exact trade-off:

- **VRR Always reduces panel draw modestly** (`−0.19 W` at 50 % brightness, `−0.74 W` at 100 % brightness), because the OLED refreshes slower when static.
- **VRR Always raises APU draw by `+0.51` to `+0.55 W` on every single step** (`2.37 W → 2.88–2.92 W`), because variable blanking prevents AMD's deeper display/memory low-power states.
- Net effect: VRR Always is **+0.36 W worse** than fixed `120 Hz Off` at 50 % brightness and only **−0.24 W** better at 100 % brightness — nowhere near **Fixed 48 Hz (`−1.75` to `−1.77 W`)**, which lowers both APU (`2.18 W`) and panel/rest (`−1.54` to `−1.59 W`).

---

## 4. PSR / Panel Replay Check (`amdgpu.dcfeaturemask=0xA`)

- With default `amdgpu.dcfeaturemask=0x2` on Linux `7.3.7`:
  - Kernel logs `eDP-1: PSR support 0, DC PSR ver 0, sink PSR ver 4 DPCD caps 0x3a su_y_granularity 4`.
  - Debugfs confirms `psr_capability`: `Sink support: yes [0x04], Driver support: yes`, `psr_state = 0`, `psr_residency = 0`.
  - `replay_capability`: `Sink support: no` (the panel does not support Panel Replay).
- Booting with `amdgpu.dcfeaturemask=0xA` (`0x2 | 0x8` = `DC_PSR_MASK`):
  - After 5 s idle, `psr_state` entered `6` (and `psr_residency` became non-zero between checks).
  - Three repeat sweeps at `50 %` brightness (`0 / 50 / 100 %` gray, `120 Hz` & `48 Hz`; Runs 2 & 3 settled with `--min-s 30` after Run 1's post-reboot activity subsided):

| Mode & Gray (50 % Br.) | Default (`0x2`) | `0xA` Settled Mean (`r2` & `r3`) | Diff | APU (`0x2` → `0xA`) |
| --- | ---: | ---: | ---: | ---: |
| 120 Hz · 0 % Black | 5.93 W | 5.92 ± 0.18 W | −0.01 W | 2.44 → 2.48 W |
| 120 Hz · 50 % Gray | 6.47 W | 6.11 ± 0.18 W | −0.36 W | 2.35 → 2.42 W |
| 120 Hz · 100 % White | 8.09 W | 7.56 ± 0.00 W | −0.54 W | 2.35 → 2.41 W |
| **120 Hz Mean** | **6.83 W** | **6.53 W** | **−0.30 W** | **2.38 → 2.43 W** |
| 48 Hz · 0 % Black | 4.43 W | 4.30 ± 0.00 W | −0.13 W | 2.21 → 2.19 W |
| 48 Hz · 50 % Gray | 4.43 W | 4.82 ± 0.25 W | +0.39 W | 2.18 → 2.18 W |
| 48 Hz · 100 % White | 5.91 W | 6.08 ± 0.37 W | +0.18 W | 2.17 → 2.22 W |
| **48 Hz Mean** | **4.92 W** | **5.06 W** | **+0.14 W** | **2.19 → 2.20 W** |

Once settled, `dcfeaturemask=0xA` is roughly a wash at `48 Hz` (`+0.14 W`, within run-to-run noise) and at best trims `~0.2–0.3 W` at `120 Hz`.

---

## 5. KDE Plasma 6 (Wayland) vs. Linux Mint (X11) — 100% Brightness Comparison

Comparing identical 100 % brightness grayscale sweeps (`0–100 %` gray, tic-to-tic `BAT0/energy_now`):

| Mode (100 % Br., Mean) | Mint X11 (`7.0.0`) | KDE Wayland (`7.3.7`) | Difference |
| --- | ---: | ---: | ---: |
| 120 Hz · VRR Off | 12.26 W *(APU 4.84 W)* | **8.05 W** *(APU 2.37 W)* | **−4.21 W** |
| 48 Hz · VRR Off | 10.50 W *(APU 3.68 W)* | **6.30 W** *(APU 2.18 W)* | **−4.20 W** |

---

## 6. Practical Recommendations

- **Everyday plugged in:** `120 Hz` + **Adaptive Sync: Auto** (smooth desktop with zero VRR APU tax; VRR activates only for fullscreen games/video).
- **Maximum battery life unplugged:** **`48 Hz`** (saves **~1.5–1.8 W** / ~22–27 % total power, down to **4.3–4.4 W** total on dark content).
- **Dark mode matters most at high brightness:** `0 %` black and `25 %` dark gray (`#404040`) draw essentially the same power; pure white adds **+1.5–2.2 W** at 50 % brightness and **+4.9–5.9 W** at 100 % brightness.
