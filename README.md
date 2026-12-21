# HP OmniBook Fan Curves

A desktop editor and background fan controller for the **HP OmniBook X Flip 16-ar0xxx**, board **8DA8**. BIOS **F.11** was tested on the laptop. Other BIOS versions on board 8DA8 are tried automatically when the expected firmware methods respond and confirm control requests. It includes four editable curves, timed Fan Boost, live hardware temperatures, battery charge limits, and display refresh-rate and VRR controls.

| Desktop or distribution | Setup |
| --- | --- |
| Linux Mint 22 Cinnamon | [Install the Cinnamon application and background service](docs/mint.md) |
| NixOS | [Use the NixOS module and optional Plasma 6 widget](docs/nixos.md) |

![Panel widget showing fan speed, HP thermal modes, custom fan curves, battery charging limits, and live temperatures](docs/thermal-controls.png)

## What works

- **Quiet, Balanced, Cool, and Performance** each have their own editable curve. Automatic is the initial selection.
- Curve points can request 0–4,500 RPM in 50 RPM steps. Targets below 3,000 RPM, including fan-off, can run the fan slower than HP would and have no separate temperature cutoff. See the [operating limits](docs/firmware.md#operating-limits).
- The background service applies the curve independently of the desktop editor. The kernel module limits the duration of an override if the service stops responding.
- **Fan Boost** requests up to 4,500 RPM for up to 30 seconds and then returns to the selected fan mode.
- The editor shows live CPU, GPU, SSD, system, and Wi-Fi temperatures where the kernel exposes them.
- The separate HP firmware buttons use the kernel's readable HP profile interface when available.
- A root-owned service handles control requests from authorized local users without per-button password prompts.
- Battery charging controls expose both the **HP hard 80% limit** (`Battery Health Manager`, when supported) and the optional Linux **Custom soft limit** with editable stop and resume thresholds (defaults: stop at 80%, resume at 75%).
- **Quick charge buttons** in the editor and the Cinnamon applet: **Hold** stops charging at the current level and resumes 5 points lower, and **79–75%** turns on the soft limit at 79% with resume at 75%.
- **Power Mode on plug and unplug:** the background service sets the power-profiles-daemon profile and the HP thermal mode when it starts and whenever AC is plugged in or unplugged. The defaults are **Power Saver** with HP Quiet on battery and **Balanced** with HP Balanced when plugged in. Pick other presets under **Power Mode** in the editor or the Cinnamon applet. A profile chosen elsewhere, for example in Plasma, lasts until the next plug, unplug or reboot.
- **Display & VRR** switches the OLED panel's refresh rate (48 or 120 Hz on the tested panel) and its variable refresh rate. On Plasma Wayland, the Plasma widget and the editor set an **Adaptive Sync** policy (Off, Auto or Always) through KScreen, and changes apply at once. On Cinnamon (X11), a **Forced VRR** toggle applies after you sign out and back in, and the Cinnamon applet returns the panel to its highest rate when you plug in. See the [NixOS notes](docs/nixos.md#display--vrr-plasma-wayland) and the [Mint VRR findings](docs/mint-vrr-display-findings.md).
- Panel widgets are included for both **Plasma 6** (NixOS) and **Cinnamon** (Linux Mint).
- The [power management notes](docs/power-management.md) cover charge thresholds and the read-only battery research tool.
- The [HP companion notes](docs/hp-companion.md) map the Windows app's other features to Linux interfaces and include a Windows capture tool.

On the original hardware under NixOS, a custom curve raised the observed fan speed from 3,150 to 3,550 RPM. Returning to Automatic restored 3,150 RPM. Fan Boost reached 4,450 RPM against a 4,500 RPM request and returned to firmware control after its timeout. The Mint instructions are an adaptation. Hardware testing on Mint is still needed.

Check the target system before installing anything:

```sh
cat /sys/class/dmi/id/board_name /sys/class/dmi/id/bios_version
```

The board must report `8DA8`. Record the BIOS version with any test results. The kernel modules also check the HP vendor and expected ACPI methods before use.

## Repository layout

- [app/](app/) contains the shared curve editor, controller, presets, and sensor reader.
- [driver/](driver/) contains the board-specific Linux kernel module.
- [packaging/mint/](packaging/mint/) contains the Cinnamon launcher and Mint service installer.
- [packaging/nixos/](packaging/nixos/) contains the Nix packages, NixOS module, and standalone Plasma widget.
- [tools/battery-query/](tools/battery-query/) contains the read-only battery policy probe.
- [docs/firmware.md](docs/firmware.md) records the firmware evidence and supporting sources.

The source is available under [GPL-2.0-only](LICENSES/GPL-2.0-only.txt).
