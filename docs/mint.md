# HP OmniBook Fan Curves for Linux Mint Cinnamon

A Cinnamon menu app and systemd background service for four editable fan curves. It includes a 30-second Fan Boost and live CPU, GPU, SSD, system, and Wi-Fi temperatures when the kernel exposes those sensors.

## Check the laptop first

The hardware interface was verified on an **HP OmniBook X Flip 16-ar0xxx with board 8DA8 and BIOS F.11**. Other OmniBooks may use different fan firmware. The installer checks the vendor and board. The driver also checks the firmware interface before accepting fan targets. Other BIOS versions on board 8DA8 use the same automatic compatibility checks. Report the BIOS version with any results.

Open a terminal in the extracted folder and run:

```sh
sh ./packaging/mint/install.sh --check
```

Installation targets Linux Mint 22 Cinnamon and builds a module for the currently running kernel. Fan control was tested on the original laptop under NixOS with kernel 7.2.10. The Mint installer and app are an adaptation and have not been tested on physical Mint hardware.

## Install on Mint 22 Cinnamon

```sh
sudo apt update
sudo apt install acpica-tools build-essential "linux-headers-$(uname -r)" kmod python3 python3-pyqt6
export OMNIBOOK_RELEASE_ARCHIVE="/absolute/path/to/omnibook-fan-curves.tar.gz"
export OMNIBOOK_RELEASE_SHA256="<SHA-256 from a trusted release channel>"
sh ./packaging/mint/install.sh
```

Use the launcher from a verified release. From a Git checkout, set `OMNIBOOK_TRUSTED_COMMIT` to the full hash of a revision you have reviewed instead of setting the two archive variables. The launcher builds modules as your user, then requests administrator access. It verifies the privileged payload checksum in a private root-owned staging directory, stages and tests the modules, and retains the previous app, units, and enablement links until the new services start successfully. It grants the installing account access through the `omnibook-control` group. Sign out and back in once to activate the membership. The installed controls then work without password prompts. Keep the extracted folder for future kernel updates.

Open **HP Fan Curves** from the Cinnamon application menu. Right-click the menu result and choose **Add to panel** if you want a launcher shortcut, or open Cinnamon **Applets** settings and add the **HP Thermal & Battery** panel applet (`omnibook-thermal@omnibook`) for quick mode/curve switches, Fan Boost, live temperatures, and battery limit status. The desktop app can be closed while the background services run.

- Choose **Quiet**, **Balanced**, **Cool**, or **Performance** in the curve editor.
- Edit the CPU temperature and RPM points, then select **Save and Apply**. **Save Curves** stores edits without changing the selected curve.
- Choose **Use Automatic** to return the fan to HP firmware control. Automatic is the initial setting after a fresh install.
- **Fan Boost** requests 4,500 RPM for up to 30 seconds, then resumes the selected fan mode.
- The separate **HP firmware modes** buttons are enabled when the running HP driver exposes a readable profile. Older kernels may leave them disabled. The installer does not patch or replace the stock HP driver.

Curves use target points from 0 to 4,500 RPM in 50 RPM steps. Temperatures must increase strictly between 30°C and 82°C. To request fan-off over an idle temperature range, set the first two points to 0 RPM at the ends of that range. For example, use 30°C and 50°C, then add higher-speed points as the CPU warms up. The live RPM reading shows the actual fan speed.

Targets below 3,000 RPM, including 0 RPM, have no separate temperature cutoff, so end the curve with higher-speed points for warm temperatures. The fan returns to HP firmware control below the curve's first temperature, if sensor readings fail, or if the service stops renewing the override. For targets of 3,000 RPM and above, HP also retains control when its sampled speed is at least as high as the request. Fan Boost has a separate temperature cutoff.

## Kernel updates and Secure Boot

The installer registers kernel hooks under `/etc/kernel/postinst.d/omnibook-fan-curves`, `/etc/kernel/header_postinst.d/omnibook-fan-curves`, and `/etc/kernel/postrm.d/omnibook-fan-curves`, using the root-owned driver sources installed in `/usr/local/lib/omnibook-fan-curves/driver-src/`. When a new Mint/Ubuntu kernel and its matching headers are installed via `apt` or Update Manager, the hooks rebuild modules for that kernel if unsigned modules can be loaded. Reinstalling the app preserves modules for other installed kernels, and removing a kernel clears its modules. If the running kernel has no usable fan module, HP automatic fan control stays active. You can rebuild manually with `sh ./packaging/mint/install.sh`, which keeps your saved curves.

When Secure Boot or kernel signature enforcement is active, the hook keeps existing signed modules and warns if the target kernel needs manually signed modules. Boot into that kernel with matching headers and run `sh ./packaging/mint/install.sh --build-only`. Sign both reported modules (`driver/omnibook-fan-probe.ko` and `driver/omnibook-charge-control.ko`) using an enrolled Machine Owner Key, then run `sh ./packaging/mint/install.sh --install-built driver/omnibook-fan-probe.ko`. For a fan-only installation, sign the fan module and pass `--without-charge` to `--install-built`. See [Ubuntu's Secure Boot signing documentation](https://documentation.ubuntu.com/security/security-features/platform-protections/secure-boot/).

## Check or remove

```sh
systemctl status omnibook-fan-curves.service
sudo journalctl -b -u omnibook-fan-curves.service
sudo sh ./packaging/mint/uninstall.sh
```

The fan and charge-limit daemons run with no capabilities in a strict systemd sandbox. The `omnibook-fan-driver.service` and `omnibook-charge-driver.service` oneshots load the kernel modules just before each daemon starts. If a driver did not load, check `sudo journalctl -b -u omnibook-fan-driver.service`.

Removal stops the service and unloads the driver. Saved curves remain at `/var/lib/omnibook-fan-curves/curves.json`.

## Battery charging

When the charge module was built alongside the fan module, the installer also starts the charge-limit service. Use **Battery charging** in the editor, the **HP Thermal & Battery** Cinnamon panel applet, or the CLI (`hp-charge-limit set 80 5`, `hp-charge-limit enable`, `hp-charge-limit native-enable`). When supported on board 8DA8, the **HP hard 80% limit** (`Battery Health Manager`) is exposed alongside the **Custom soft limit**, and both the editor and panel applet display the live charging state and which limit is holding charging. On Secure Boot systems the charge module must be signed separately before it can load.

See [power management](power-management.md) for HP Battery Care, Linux charge thresholds, and the separate research probe.

For a fan-only upgrade, pass `--install-built FILE --without-charge`. This removes the old charge service, launcher, and modules and retains the charge preferences.
