const Applet = imports.ui.applet;
const Clutter = imports.gi.Clutter;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const Mainloop = imports.mainloop;
const Pango = imports.gi.Pango;
const PopupMenu = imports.ui.popupMenu;
const St = imports.gi.St;
const Tooltips = imports.ui.tooltips;

const THERMAL_HELPER = "/usr/local/lib/omnibook-fan-curves/thermal";
const EDITOR_HELPER = "/usr/local/lib/omnibook-fan-curves/open-curve-editor";
const CHARGE_HELPER = "/usr/local/bin/hp-charge-limit";
const DISPLAY_HELPER = "/usr/local/lib/omnibook-fan-curves/display-vrr";
const POWER_HELPER = "/usr/local/lib/omnibook-fan-curves/power-mode";
const AWAKE_HELPER = "/usr/local/lib/omnibook-fan-curves/screen-awake";

const AWAKE_MODES = [
    { key: "30m", label: "30m", tip: "Keep awake for 30 minutes" },
    { key: "1h", label: "1h", tip: "Keep awake for 1 hour" },
    { key: "2h", label: "2h", tip: "Keep awake for 2 hours" },
    { key: "unlimited", label: "∞", tip: "Keep awake indefinitely (unlimited)" },
    { key: "off", label: "Off", tip: "Allow normal screen blanking and sleep" }
];

const AWAKE_PANEL_MODES = [
    {
        key: "keep-bright",
        oledOff: false,
        label: "Keep Bright",
        tip: "Keep the OLED panel lit while awake"
    },
    {
        key: "oled-off",
        oledOff: true,
        label: "OLED Off (60s)",
        tip: "Keep Linux and audio awake; dim OLED at 40s idle and turn panel off at 60s idle"
    }
];

const MODES = [
    { key: "cool", label: "Cool" },
    { key: "quiet", label: "Quiet" },
    { key: "balanced", label: "Balanced" },
    { key: "performance", label: "Performance" }
];

const POWER_MODES = [
    { key: "power-saver", label: "Power Saver" },
    { key: "balanced", label: "Balanced" },
    { key: "performance", label: "Performance" }
];

const SENSOR_NAMES = {
    cpu: "CPU",
    gpu: "GPU",
    ssd: "SSD",
    system: "System",
    wifi: "Wi-Fi"
};

function runCommandAsync(argv, callback) {
    try {
        const proc = Gio.Subprocess.new(
            argv,
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
        );
        proc.communicate_utf8_async(null, null, (source, res) => {
            try {
                const [, stdout, stderr] = source.communicate_utf8_finish(res);
                callback({
                    ok: source.get_successful(),
                    stdout: stdout || "",
                    stderr: stderr || ""
                });
            } catch (err) {
                callback({ ok: false, stdout: "", stderr: String(err) });
            }
        });
    } catch (err) {
        callback({ ok: false, stdout: "", stderr: String(err) });
    }
}

class OmnibookThermalApplet extends Applet.IconApplet {
    constructor(metadata, orientation, panelHeight, instanceId) {
        super(orientation, panelHeight, instanceId);
        this.set_applet_icon_symbolic_path(`${metadata.path}/omnibook-fan-symbolic.svg`);
        this.set_applet_tooltip("HP Thermal & Battery");

        this._activeMode = "";
        this._hpModes = [];
        this._fanRpm = "";
        this._fan = {};
        this._temperatures = [];
        this._boostActive = false;
        this._activeCurve = "unavailable";
        this._fanViewOverride = null;
        this._charge = {};
        this._display = {};
        this._displayRateKeys = "";
        this._displayRateButtons = {};
        this._awake = {};
        this._awakePickerOpen = false;
        this._power = {};
        this._lastOnBattery = null;
        this._upowerSignalId = 0;
        this._chargeEdited = false;
        this._syncingEntries = false;
        this._pending = false;
        this._message = "";
        this._fanSeq = 0;
        this._chargeSeq = 0;
        this._displaySeq = 0;
        this._awakeSeq = 0;
        this._powerSeq = 0;
        this._refreshTimerId = 0;
        this._destroyed = false;

        this.menuManager = new PopupMenu.PopupMenuManager(this);
        this.menu = new Applet.AppletPopupMenu(this, orientation);
        this.menuManager.addMenu(this.menu);

        this._buildMenu();
        this._watchPowerState();
        this.menu.connect("open-state-changed", (_menu, isOpen) => {
            if (isOpen) {
                this._refresh();
                this._startTimer();
            } else {
                this._stopTimer();
                this._fanViewOverride = null;
                this._awakePickerOpen = false;
            }
        });
    }

    on_applet_clicked() {
        this.menu.toggle();
    }

    on_applet_removed_from_panel() {
        this._destroyed = true;
        this._stopTimer();
        if (this._upowerSignalId) {
            Gio.DBus.system.signal_unsubscribe(this._upowerSignalId);
            this._upowerSignalId = 0;
        }
        if (this.menu) {
            this.menu.destroy();
            this.menu = null;
        }
    }

    _watchPowerState() {
        try {
            Gio.DBus.system.call(
                "org.freedesktop.UPower",
                "/org/freedesktop/UPower",
                "org.freedesktop.DBus.Properties",
                "Get",
                new GLib.Variant("(ss)", ["org.freedesktop.UPower", "OnBattery"]),
                null,
                Gio.DBusCallFlags.NONE,
                -1,
                null,
                (conn, res) => {
                    if (this._destroyed) {
                        return;
                    }
                    try {
                        const reply = conn.call_finish(res);
                        this._lastOnBattery = reply.deep_unpack()[0].deep_unpack();
                    } catch (_err) {
                        // Ignore if UPower is unavailable.
                    }
                }
            );
            this._upowerSignalId = Gio.DBus.system.signal_subscribe(
                "org.freedesktop.UPower",
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                "/org/freedesktop/UPower",
                "org.freedesktop.UPower",
                Gio.DBusSignalFlags.NONE,
                (_conn, _sender, _path, _iface, _signal, params) => {
                    if (this._destroyed) {
                        return;
                    }
                    try {
                        const [, changed] = params.deep_unpack();
                        if (!changed || !("OnBattery" in changed)) {
                            return;
                        }
                        const onBattery = changed.OnBattery.deep_unpack();
                        const pluggedIn = this._lastOnBattery === true && onBattery === false;
                        this._lastOnBattery = onBattery;
                        if (pluggedIn && GLib.file_test(DISPLAY_HELPER, GLib.FileTest.IS_EXECUTABLE)) {
                            runCommandAsync([DISPLAY_HELPER, "rate-max"], () => {
                                if (!this._destroyed && this.menu && this.menu.isOpen) {
                                    this._refresh();
                                }
                            });
                        } else if (this.menu && this.menu.isOpen) {
                            this._refresh();
                        }
                    } catch (_err) {
                        // Ignore malformed D-Bus signals.
                    }
                }
            );
        } catch (_err) {
            this._upowerSignalId = 0;
        }
    }

    _startTimer() {
        this._stopTimer();
        this._refreshTimerId = Mainloop.timeout_add(2500, () => {
            if (this._destroyed || !this.menu.isOpen) {
                this._refreshTimerId = 0;
                return false;
            }
            if (!this._pending) {
                this._refresh();
            }
            return true;
        });
    }

    _stopTimer() {
        if (this._refreshTimerId) {
            Mainloop.source_remove(this._refreshTimerId);
            this._refreshTimerId = 0;
        }
    }

    _makeButton(label, onClick) {
        const button = new St.Button({
            label: label,
            style_class: "omnibook-button",
            reactive: true,
            can_focus: true,
            x_expand: true
        });
        button.connect("clicked", () => {
            if (button.reactive) {
                onClick();
            }
        });
        return button;
    }

    _setButtonState(button, enabled, selected) {
        button.reactive = enabled;
        button.can_focus = enabled;
        if (enabled) {
            button.remove_style_pseudo_class("insensitive");
        } else {
            button.add_style_pseudo_class("insensitive");
        }
        if (selected) {
            button.add_style_class_name("omnibook-button-selected");
        } else {
            button.remove_style_class_name("omnibook-button-selected");
        }
    }

    _makeEqualRow(spacing = 6) {
        return new St.Widget({
            x_expand: true,
            layout_manager: new Clutter.BoxLayout({
                homogeneous: true,
                spacing: spacing
            })
        });
    }

    _makeLabel(text, styleClass, wrap) {
        const label = new St.Label({ text: text, style_class: styleClass || "omnibook-text" });
        if (wrap) {
            label.clutter_text.line_wrap = true;
            label.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        }
        return label;
    }

    _buildMenu() {
        const section = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            activate: false
        });
        const root = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-popup",
            x_expand: true
        });
        section.addActor(root, { expand: true, span: -1 });
        this.menu.addMenuItem(section);

        this._fanHeading = this._makeLabel("Fan speed unavailable", "omnibook-heading", false);
        this._fanDecisionLabel = this._makeLabel("Loading…", "omnibook-text", true);
        root.add_child(this._fanHeading);
        root.add_child(this._fanDecisionLabel);

        const fanModeRow = this._makeEqualRow(6);
        this._hpViewButton = this._makeButton("HP Default", () => {
            this._fanViewOverride = "hp";
            if (this._activeCurve !== "auto" && this._activeCurve !== "unavailable") {
                this._runAction([THERMAL_HELPER, "curve", "auto"], false);
            } else {
                this._render();
            }
        });
        this._customViewButton = this._makeButton("Custom Curves", () => {
            this._fanViewOverride = "custom";
            this._render();
        });
        fanModeRow.add_child(this._hpViewButton);
        fanModeRow.add_child(this._customViewButton);
        root.add_child(fanModeRow);

        this._hpModesBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._hpModesBox.add_child(this._makeLabel("HP Thermal Mode", "omnibook-subheading", false));
        this._hpModeButtons = {};
        for (let row = 0; row < 2; row++) {
            const box = this._makeEqualRow(6);
            for (let col = 0; col < 2; col++) {
                const mode = MODES[row * 2 + col];
                const button = this._makeButton(mode.label, () => {
                    if (mode.key !== this._activeMode) {
                        this._runAction([THERMAL_HELPER, "set", mode.key], false);
                    }
                });
                this._hpModeButtons[mode.key] = button;
                box.add_child(button);
            }
            this._hpModesBox.add_child(box);
        }
        root.add_child(this._hpModesBox);

        this._customCurvesBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._customCurvesBox.hide();
        this._customCurvesBox.add_child(this._makeLabel("Custom Fan Curves", "omnibook-subheading", false));
        this._curveButtons = {};
        for (let row = 0; row < 2; row++) {
            const box = this._makeEqualRow(6);
            for (let col = 0; col < 2; col++) {
                const mode = MODES[row * 2 + col];
                const button = this._makeButton(mode.label, () => {
                    this._fanViewOverride = null;
                    if (mode.key !== this._activeCurve) {
                        this._runAction([THERMAL_HELPER, "curve", mode.key], false);
                    }
                });
                this._curveButtons[mode.key] = button;
                box.add_child(button);
            }
            this._customCurvesBox.add_child(box);
        }
        this._editCurvesButton = this._makeButton("Edit Curves…", () => {
            try {
                Gio.Subprocess.new([EDITOR_HELPER], Gio.SubprocessFlags.NONE);
                this.menu.close();
            } catch (err) {
                this._message = String(err);
                this._render();
            }
        });
        this._customCurvesBox.add_child(this._editCurvesButton);
        root.add_child(this._customCurvesBox);

        this._boostButton = this._makeButton("Fan Boost (30 seconds)", () => {
            this._runAction([THERMAL_HELPER, this._boostActive ? "auto" : "boost"], false);
        });
        root.add_child(this._boostButton);

        this._batteryBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._batteryBox.hide();
        root.add_child(this._batteryBox);

        const batteryHeader = this._makeEqualRow(6);
        this._batteryHeading = this._makeLabel("Battery", "omnibook-heading", false);
        this._batteryHeading.x_expand = true;
        this._batteryHeading.x_align = Clutter.ActorAlign.FILL;
        this._batteryHeading.y_align = Clutter.ActorAlign.CENTER;
        this._batteryHeading.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        this._nativeLimitButton = this._makeButton("HP hard 80% limit", () => {
            const native = this._charge.native_limit;
            if (native === "on" || native === "off") {
                this._runAction([
                    CHARGE_HELPER,
                    native === "on" ? "native-disable" : "native-enable"
                ], false);
            }
        });
        this._nativeLimitButton.hide();
        batteryHeader.add_child(this._batteryHeading);
        batteryHeader.add_child(this._nativeLimitButton);
        this._batteryBox.add_child(batteryHeader);

        this._chargeDecisionLabel = this._makeLabel("", "omnibook-text", true);
        this._batteryBox.add_child(this._chargeDecisionLabel);

        this._softLimitInputsRow = new St.BoxLayout({
            style_class: "omnibook-row",
            x_expand: true
        });
        this._softLimitInputsRow.add_child(this._makeLabel("Stop at", "omnibook-text", false));
        this._stopEntry = new St.Entry({ text: "80", style_class: "omnibook-entry" });
        this._stopEntry.clutter_text.connect("text-changed", () => {
            if (!this._syncingEntries) {
                this._chargeEdited = true;
                this._updateChargeSaveButton();
            }
        });
        this._softLimitInputsRow.add_child(this._stopEntry);
        this._softLimitInputsRow.add_child(this._makeLabel("%  Resume at", "omnibook-text", false));
        this._resumeEntry = new St.Entry({ text: "75", style_class: "omnibook-entry" });
        this._resumeEntry.clutter_text.connect("text-changed", () => {
            if (!this._syncingEntries) {
                this._chargeEdited = true;
                this._updateChargeSaveButton();
            }
        });
        this._softLimitInputsRow.add_child(this._resumeEntry);
        this._softLimitInputsRow.add_child(this._makeLabel("%", "omnibook-text", false));
        this._batteryBox.add_child(this._softLimitInputsRow);

        this._softLimitActionsRow = this._makeEqualRow(6);
        this._softLimitToggleButton = this._makeButton("Enable Limit", () => {
            this._runAction([
                CHARGE_HELPER,
                this._charge.enabled ? "disable" : "enable"
            ], false);
        });
        this._saveChargeButton = this._makeButton("Save", () => {
            const parsed = this._parsedThresholds();
            if (!parsed) {
                return;
            }
            this._runAction([
                CHARGE_HELPER,
                "set",
                String(parsed.stop),
                String(parsed.stop - parsed.resume)
            ], true);
        });
        this._saveChargeButton.add_style_class_name("omnibook-button-compact");
        this._holdNowButton = this._makeButton("Hold", () => {
            this._runAction([CHARGE_HELPER, "hold-now"], true);
        });
        this._holdNowButton.add_style_class_name("omnibook-button-compact");
        this._holdNowTooltip = new Tooltips.Tooltip(
            this._holdNowButton,
            "Disable charging now (stop at current %, resume 5% lower)"
        );
        this._preset79Button = this._makeButton("79-75%", () => {
            this._runAction([CHARGE_HELPER, "set-enable", "79", "4"], true);
        });
        this._preset79Button.add_style_class_name("omnibook-button-compact");
        this._preset79Tooltip = new Tooltips.Tooltip(
            this._preset79Button,
            "Enable soft limit: stop at 79%, resume at 75%"
        );
        const softQuickActions = new St.BoxLayout({
            style_class: "omnibook-quick-row",
            x_expand: true
        });
        softQuickActions.add_child(this._saveChargeButton);
        softQuickActions.add_child(this._holdNowButton);
        softQuickActions.add_child(this._preset79Button);
        this._softLimitActionsRow.add_child(this._softLimitToggleButton);
        this._softLimitActionsRow.add_child(softQuickActions);
        this._batteryBox.add_child(this._softLimitActionsRow);

        this._displayBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._displayBox.hide();
        root.add_child(this._displayBox);

        const displayHeader = this._makeEqualRow(6);
        this._displayHeading = this._makeLabel("Display & VRR", "omnibook-heading", false);
        this._displayHeading.x_expand = true;
        this._displayHeading.x_align = Clutter.ActorAlign.FILL;
        this._displayHeading.y_align = Clutter.ActorAlign.CENTER;
        this._displayHeading.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        this._screenAwakeButton = this._makeButton("Keep Screen On · Off", () => {
            this._awakePickerOpen = !this._awakePickerOpen;
            this._render();
        });
        this._screenAwakeButton.add_style_class_name("omnibook-button-compact");
        this._screenAwakeButton.hide();
        this._screenAwakeTooltip = new Tooltips.Tooltip(
            this._screenAwakeButton,
            "Prevent screen dimming, blanking, lock, and idle sleep (30m, 1h, 2h, unlimited, off)"
        );
        displayHeader.add_child(this._displayHeading);
        displayHeader.add_child(this._screenAwakeButton);
        this._displayBox.add_child(displayHeader);

        this._awakePickerBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._awakePickerBox.hide();
        this._awakePickerRow = this._makeEqualRow(4);
        this._awakeModeButtons = {};
        this._awakeModeTooltips = [];
        for (const preset of AWAKE_MODES) {
            const button = this._makeButton(preset.label, () => {
                this._awakePickerOpen = false;
                this._runAction([AWAKE_HELPER, "set", preset.key], false);
            });
            button.add_style_class_name("omnibook-button-compact");
            this._awakeModeTooltips.push(new Tooltips.Tooltip(button, preset.tip));
            this._awakeModeButtons[preset.key] = button;
            this._awakePickerRow.add_child(button);
        }
        this._awakePickerBox.add_child(this._awakePickerRow);

        const awakePanelRow = this._makeEqualRow(6);
        this._awakePanelButtons = {};
        for (const panelMode of AWAKE_PANEL_MODES) {
            const button = this._makeButton(panelMode.label, () => {
                this._runAction([AWAKE_HELPER, "panel", panelMode.key], false);
            });
            button.add_style_class_name("omnibook-button-compact");
            this._awakeModeTooltips.push(new Tooltips.Tooltip(button, panelMode.tip));
            this._awakePanelButtons[panelMode.key] = button;
            awakePanelRow.add_child(button);
        }
        this._awakePickerBox.add_child(awakePanelRow);
        this._displayBox.add_child(this._awakePickerBox);

        this._displaySummaryLabel = this._makeLabel("", "omnibook-text", true);
        this._displayDecisionLabel = this._makeLabel("", "omnibook-text", true);
        this._displayBox.add_child(this._displaySummaryLabel);
        this._displayBox.add_child(this._displayDecisionLabel);

        this._vrrToggleButton = this._makeButton("VRR · Off", () => {
            if (this._display.vrr_capable) {
                this._runAction([
                    DISPLAY_HELPER,
                    this._display.vrr_configured ? "vrr-disable" : "vrr-enable"
                ], false);
            }
        });
        this._vrrToggleButton.add_style_class_name("omnibook-button-compact");
        this._vrrToggleTooltip = new Tooltips.Tooltip(
            this._vrrToggleButton,
            "Toggle Forced X11/Cinnamon VRR (48–120 Hz)"
        );

        this._displayRatesRow = this._makeEqualRow(6);
        this._displayRatesRow.add_child(this._vrrToggleButton);
        this._displayBox.add_child(this._displayRatesRow);

        this._powerBox = new St.BoxLayout({
            vertical: true,
            style_class: "omnibook-section",
            x_expand: true
        });
        this._powerBox.hide();
        root.add_child(this._powerBox);

        this._powerBox.add_child(this._makeLabel("Power Mode", "omnibook-heading", false));
        this._powerSummaryLabel = this._makeLabel("", "omnibook-text", true);
        this._powerBox.add_child(this._powerSummaryLabel);

        this._powerBox.add_child(this._makeLabel("On Battery", "omnibook-subheading", false));
        this._batteryPowerButtons = {};
        const batteryPowerRow = this._makeEqualRow(6);
        for (const mode of POWER_MODES) {
            const button = this._makeButton(mode.label, () => {
                if (mode.key !== this._power.battery) {
                    this._runAction([POWER_HELPER, "set-battery", mode.key], false);
                }
            });
            button.add_style_class_name("omnibook-button-compact");
            this._batteryPowerButtons[mode.key] = button;
            batteryPowerRow.add_child(button);
        }
        this._powerBox.add_child(batteryPowerRow);

        this._powerBox.add_child(this._makeLabel("Plugged in", "omnibook-subheading", false));
        this._acPowerButtons = {};
        const acPowerRow = this._makeEqualRow(6);
        for (const mode of POWER_MODES) {
            const button = this._makeButton(mode.label, () => {
                if (mode.key !== this._power.ac) {
                    this._runAction([POWER_HELPER, "set-ac", mode.key], false);
                }
            });
            button.add_style_class_name("omnibook-button-compact");
            this._acPowerButtons[mode.key] = button;
            acPowerRow.add_child(button);
        }
        this._powerBox.add_child(acPowerRow);

        this._messageLabel = this._makeLabel("", "omnibook-message", true);
        this._messageLabel.hide();
        root.add_child(this._messageLabel);

        this._tempsBox = new St.BoxLayout({ vertical: true, x_expand: true });
        this._tempsBox.hide();
        root.add_child(this._tempsBox);
    }

    _parsedThresholds() {
        const stopText = this._stopEntry.get_text().trim();
        const resumeText = this._resumeEntry.get_text().trim();
        if (!/^[0-9]+$/.test(stopText) || !/^[0-9]+$/.test(resumeText)) {
            return null;
        }
        const stop = parseInt(stopText, 10);
        const resume = parseInt(resumeText, 10);
        if (stop < 2 || stop > 100 || resume < 1 || resume >= stop) {
            return null;
        }
        return { stop, resume };
    }

    _updateChargeSaveButton() {
        const valid = this._chargeEdited && this._parsedThresholds() !== null;
        this._setButtonState(this._saveChargeButton, !this._pending && valid, false);
    }

    _runAction(argv, isChargeSave) {
        if (this._pending) {
            return;
        }
        this._pending = true;
        this._message = "";
        this._render();
        runCommandAsync(argv, (result) => {
            if (this._destroyed) {
                return;
            }
            this._pending = false;
            if (!result.ok) {
                this._message = result.stderr.trim() || "Could not apply the setting.";
            } else if (isChargeSave) {
                this._chargeEdited = false;
            }
            this._render();
            this._refresh();
        });
    }

    _refresh() {
        const fanSeq = ++this._fanSeq;
        runCommandAsync([THERMAL_HELPER, "status"], (result) => {
            if (this._destroyed || fanSeq !== this._fanSeq) {
                return;
            }
            if (result.ok) {
                const lines = result.stdout.trim().split("\n");
                this._activeMode = lines[0] === "unavailable" ? "" : (lines[0] || "");
                this._fanRpm = /^[0-9]+$/.test(lines[1] || "") ? lines[1] : "";
                this._boostActive = lines[2] === "Y";
                this._activeCurve = lines[3] || "unavailable";
                try {
                    this._temperatures = JSON.parse(lines[4] || "[]");
                    this._hpModes = JSON.parse(lines[5] || "[]");
                    this._fan = JSON.parse(lines[6] || "{}");
                } catch (_err) {
                    this._temperatures = [];
                    this._hpModes = [];
                    this._fan = {};
                }
            } else {
                this._activeMode = "";
                this._fanRpm = "";
                this._boostActive = false;
                this._activeCurve = "unavailable";
                this._temperatures = [];
                this._hpModes = [];
                this._fan = {};
            }
            this._render();
        });

        const chargeSeq = ++this._chargeSeq;
        if (GLib.file_test(CHARGE_HELPER, GLib.FileTest.IS_EXECUTABLE)) {
            runCommandAsync([CHARGE_HELPER, "status"], (result) => {
                if (this._destroyed || chargeSeq !== this._chargeSeq) {
                    return;
                }
                if (result.ok) {
                    try {
                        this._charge = JSON.parse(result.stdout || "{}");
                        if (this._charge.service_active === true && !this._chargeEdited) {
                            this._syncingEntries = true;
                            this._stopEntry.set_text(String(this._charge.limit));
                            this._resumeEntry.set_text(String(this._charge.limit - this._charge.hysteresis));
                            this._syncingEntries = false;
                        }
                    } catch (_err) {
                        this._charge = {};
                    }
                } else {
                    this._charge = {};
                }
                this._render();
            });
        } else {
            this._charge = {};
        }

        const displaySeq = ++this._displaySeq;
        if (GLib.file_test(DISPLAY_HELPER, GLib.FileTest.IS_EXECUTABLE)) {
            runCommandAsync([DISPLAY_HELPER, "status"], (result) => {
                if (this._destroyed || displaySeq !== this._displaySeq) {
                    return;
                }
                if (result.ok) {
                    try {
                        this._display = JSON.parse(result.stdout || "{}");
                    } catch (_err) {
                        this._display = {};
                    }
                } else {
                    this._display = {};
                }
                this._render();
            });
        } else {
            this._display = {};
        }

        const awakeSeq = ++this._awakeSeq;
        if (GLib.file_test(AWAKE_HELPER, GLib.FileTest.IS_EXECUTABLE)) {
            runCommandAsync([AWAKE_HELPER, "status"], (result) => {
                if (this._destroyed || awakeSeq !== this._awakeSeq) {
                    return;
                }
                if (result.ok) {
                    try {
                        this._awake = JSON.parse(result.stdout || "{}");
                    } catch (_err) {
                        this._awake = {};
                    }
                } else {
                    this._awake = {};
                }
                this._render();
            });
        } else {
            this._awake = {};
        }

        const powerSeq = ++this._powerSeq;
        if (GLib.file_test(POWER_HELPER, GLib.FileTest.IS_EXECUTABLE)) {
            runCommandAsync([POWER_HELPER, "status"], (result) => {
                if (this._destroyed || powerSeq !== this._powerSeq) {
                    return;
                }
                if (result.ok) {
                    try {
                        this._power = JSON.parse(result.stdout || "{}");
                    } catch (_err) {
                        this._power = {};
                    }
                } else {
                    this._power = {};
                }
                this._render();
            });
        } else {
            this._power = {};
        }
    }

    _fanDecision() {
        const state = this._fan.state || "";
        if (!state) {
            return "Fan service unavailable.";
        }
        if (state === "Restoring HP fan control") {
            return "Restoring HP fan control. The firmware has not confirmed the handoff.";
        }
        if (state === "Fan Boost") {
            return `Fan boost requests ${this._fan.target} RPM.`;
        }
        if (state === "Custom curve") {
            return `The custom curve requests ${this._fan.target} RPM.`;
        }
        if (state === "Firmware cooling") {
            return "HP controls the fan for temperature safety.";
        }
        if (state === "Checking firmware fan speed") {
            return "HP controls the fan during a scheduled speed check.";
        }
        if (state === "Firmware fan speed is already sufficient") {
            return "HP already calls for at least as much cooling as the selected curve.";
        }
        if (state === "Automatic") {
            const customCurve = MODES.some(mode => mode.key === this._activeCurve);
            return customCurve
                ? "HP controls the fan below the first point of the selected curve."
                : "HP controls the fan.";
        }
        return state;
    }

    _batteryHeadingText() {
        const symbols = {
            "Charging": "▲",
            "Not charging": "⏸",
            "Discharging": "▼",
            "Full": "✓"
        };
        const symbol = symbols[this._charge.battery_status] || "";
        const parts = ["Battery"];
        if (typeof this._charge.capacity === "number") {
            parts.push(`${this._charge.capacity}%`);
        }
        if ((this._charge.battery_status === "Charging" || this._charge.battery_status === "Discharging")
                && typeof this._charge.power_watts === "number"
                && this._charge.power_watts > 0) {
            parts.push(`${this._charge.power_watts.toFixed(1)} W`);
        }
        const text = parts.join(" · ");
        return symbol ? `${text} ${symbol}` : text;
    }

    _chargeDecision() {
        const available = this._charge.service_active === true;
        const native = this._charge.native_limit;
        if (!available) {
            if (native === "on") {
                return "Charge-limit service is inactive. HP hard 80% limit is enabled.";
            }
            if (native === "unknown") {
                return "Charge-limit service is inactive. Could not verify the HP charging limit.";
            }
            return "Charge-limit service is inactive.";
        }
        const nativeNote = native === "on"
            ? (this._charge.enabled && this._charge.limit > 80
                ? " HP hard 80% limit is also on and caps charging at 80%."
                : " HP hard 80% limit is also on.")
            : (native === "unknown"
                ? " Could not verify the HP charging limit."
                : "");
        if (this._charge.state !== "Automatic charging" && this._charge.state !== "Charging paused") {
            return (this._charge.state || "") + nativeNote;
        }
        if (!this._charge.enabled) {
            if (native === "on") {
                return "HP hard 80% limit is enabled.";
            }
            if (native === "unknown") {
                return "Could not verify the HP charging limit.";
            }
            return "Custom soft limit off. HP manages charging.";
        }
        if (this._charge.online === false) {
            return "The soft limit applies when plugged in." + nativeNote;
        }
        const resume = this._charge.limit - this._charge.hysteresis;
        if (this._charge.paused && this._charge.battery_status === "Not charging") {
            return `Held by the custom soft limit at ${this._charge.limit}%. Charging resumes at ${resume}%.` + nativeNote;
        }
        if (native === "on" && this._charge.limit > 80
                && this._charge.battery_status === "Not charging"
                && typeof this._charge.capacity === "number" && this._charge.capacity >= 79) {
            return `Held by the HP hard 80% limit (custom soft limit is set to ${this._charge.limit}%).`;
        }
        if (this._charge.battery_status === "Charging"
                && typeof this._charge.capacity === "number" && this._charge.capacity < this._charge.limit) {
            return `Charging toward the ${this._charge.limit}% limit.` + nativeNote;
        }
        return `Soft limit on. Stops at ${this._charge.limit}% and resumes at ${resume}%.` + nativeNote;
    }

    _screenAwakeButtonLabel() {
        if (this._awake.active !== true) {
            return "Keep Screen On · Off";
        }
        const rem = this._awake.mode === "unlimited"
            ? "∞"
            : (this._awake.remaining_text || this._awake.mode || "On");
        if (this._awake.oled_off === true) {
            return `OLED Awake · ${rem}`;
        }
        if (this._awake.mode === "unlimited") {
            return "Keep Screen On · ∞";
        }
        return rem.length <= 4 ? `Keep Screen On · ${rem}` : `Screen On · ${rem}`;
    }

    _sensorName(sensor) {
        const name = SENSOR_NAMES[sensor.kind];
        return name && sensor.label ? `${name} (${sensor.label})` : (name || sensor.label || "");
    }

    _render() {
        const customCurve = MODES.some(mode => mode.key === this._activeCurve);
        const curvesReady = this._activeCurve !== "unavailable";
        const showCustom = this._fanViewOverride === "custom"
            ? true
            : (this._fanViewOverride === "hp" ? false : customCurve);

        this._fanHeading.set_text(
            this._fanRpm ? `Fan · ${Number(this._fanRpm).toLocaleString()} RPM` : "Fan speed unavailable"
        );
        this._fanDecisionLabel.set_text(this._fanDecision());

        this._setButtonState(this._hpViewButton, !this._pending, !showCustom);
        this._setButtonState(this._customViewButton, !this._pending && curvesReady, showCustom);
        this._hpModesBox.visible = !showCustom;
        this._customCurvesBox.visible = showCustom;

        for (const mode of MODES) {
            const available = this._hpModes.indexOf(mode.key) !== -1;
            const selected = !customCurve && !this._boostActive && mode.key === this._activeMode;
            this._setButtonState(this._hpModeButtons[mode.key], !this._pending && available, selected);
        }

        for (const mode of MODES) {
            const selected = !this._boostActive && mode.key === this._activeCurve;
            this._setButtonState(this._curveButtons[mode.key], !this._pending && curvesReady, selected);
        }
        this._setButtonState(this._editCurvesButton, !this._pending, false);

        this._boostButton.set_label(this._boostActive ? "End Fan Boost" : "Fan Boost (30 seconds)");
        this._setButtonState(
            this._boostButton,
            !this._pending && curvesReady,
            this._boostActive
        );

        const chargeAvailable = this._charge.service_active === true;
        const native = this._charge.native_limit;
        const showBattery = chargeAvailable || Boolean(native) || Boolean(this._charge.battery_status);
        this._batteryBox.visible = showBattery;
        if (showBattery) {
            this._batteryHeading.set_text(this._batteryHeadingText());
            this._chargeDecisionLabel.set_text(this._chargeDecision());

            this._nativeLimitButton.visible = Boolean(native);
            if (native) {
                const label = native === "on"
                    ? "HP hard 80% · On"
                    : (native === "off" ? "HP hard 80% · Off" : "HP hard 80% · ?");
                this._nativeLimitButton.set_label(label);
                this._setButtonState(
                    this._nativeLimitButton,
                    !this._pending && (native === "on" || native === "off"),
                    native === "on"
                );
            }

            this._softLimitInputsRow.visible = chargeAvailable;
            this._softLimitActionsRow.visible = chargeAvailable;
            if (chargeAvailable) {
                this._softLimitToggleButton.set_label(
                    this._charge.enabled ? "Disable Limit" : "Enable Limit"
                );
                this._setButtonState(this._softLimitToggleButton, !this._pending, Boolean(this._charge.enabled));
                this._updateChargeSaveButton();
                const capacity = this._charge.capacity;
                const canHold = typeof capacity === "number" && capacity >= 2;
                const holdActive = Boolean(
                    canHold
                    && this._charge.enabled
                    && this._charge.limit === capacity
                    && this._charge.hysteresis === Math.min(5, capacity - 1)
                );
                const preset79Active = Boolean(
                    this._charge.enabled
                    && this._charge.limit === 79
                    && this._charge.hysteresis === 4
                );
                this._setButtonState(this._holdNowButton, !this._pending && canHold, holdActive);
                this._setButtonState(this._preset79Button, !this._pending, preset79Active);
            }
        }

        const showDisplay = this._display.available === true;
        const showAwake = this._awake.available === true;
        this._displayBox.visible = showDisplay || showAwake;
        if (showDisplay || showAwake) {
            this._displayHeading.set_text(showDisplay ? "Display & VRR" : "Display");
            this._screenAwakeButton.visible = showAwake;
            if (showAwake) {
                const awakeOn = this._awake.active === true;
                const oledOff = this._awake.oled_off === true;
                this._screenAwakeButton.set_label(this._screenAwakeButtonLabel());
                this._setButtonState(this._screenAwakeButton, !this._pending, awakeOn);
                this._awakePickerBox.visible = this._awakePickerOpen;
                const activeAwakeKey = awakeOn ? this._awake.mode : "off";
                for (const preset of AWAKE_MODES) {
                    this._setButtonState(
                        this._awakeModeButtons[preset.key],
                        !this._pending,
                        preset.key === activeAwakeKey
                    );
                }
                for (const panelMode of AWAKE_PANEL_MODES) {
                    this._setButtonState(
                        this._awakePanelButtons[panelMode.key],
                        !this._pending,
                        panelMode.oledOff === oledOff
                    );
                }
                const remText = this._awake.remaining_text || "On";
                this.set_applet_tooltip(
                    awakeOn
                        ? (oledOff
                            ? `HP Thermal & Battery · OLED Awake (${remText}, panel off after 60s)`
                            : `HP Thermal & Battery · Keep Screen On (${remText})`)
                        : "HP Thermal & Battery"
                );
            } else {
                this._awakePickerBox.hide();
                this.set_applet_tooltip("HP Thermal & Battery");
            }

            this._displaySummaryLabel.visible = showDisplay;
            if (showDisplay) {
                this._displaySummaryLabel.set_text(this._display.summary || "");
            }
            const decisionParts = [];
            if (showDisplay && this._display.decision) {
                decisionParts.push(this._display.decision);
            }
            if (showAwake && this._awake.decision) {
                decisionParts.push(this._awake.decision);
            }
            this._displayDecisionLabel.set_text(decisionParts.join(" "));
            this._displayDecisionLabel.visible = decisionParts.length > 0;

            if (showDisplay) {
                const vrrOn = this._display.vrr_configured === true;
                this._vrrToggleButton.set_label(vrrOn ? "VRR · On" : "VRR · Off");
                this._setButtonState(
                    this._vrrToggleButton,
                    !this._pending && this._display.vrr_capable === true,
                    vrrOn
                );

                const rates = Array.isArray(this._display.rates) ? this._display.rates : [];
                const rateKey = rates.join(",");
                if (rateKey !== this._displayRateKeys) {
                    if (this._vrrToggleButton.get_parent() === this._displayRatesRow) {
                        this._displayRatesRow.remove_child(this._vrrToggleButton);
                    }
                    this._displayRatesRow.destroy_all_children();
                    this._displayRateButtons = {};
                    for (const rate of rates) {
                        const button = this._makeButton(`${rate} Hz`, () => {
                            if (rate !== this._display.rate) {
                                this._runAction([DISPLAY_HELPER, "rate", String(rate)], false);
                            }
                        });
                        button.add_style_class_name("omnibook-button-compact");
                        this._displayRateButtons[rate] = button;
                        this._displayRatesRow.add_child(button);
                    }
                    this._displayRatesRow.add_child(this._vrrToggleButton);
                    this._displayRateKeys = rateKey;
                }
                for (const rate of rates) {
                    this._setButtonState(
                        this._displayRateButtons[rate],
                        !this._pending,
                        rate === this._display.rate
                    );
                }
                this._displayRatesRow.visible = rates.length > 0 || this._display.vrr_capable === true;
            } else {
                this._displayRatesRow.hide();
            }
        } else {
            this.set_applet_tooltip("HP Thermal & Battery");
        }

        const showPower = this._power.available === true;
        this._powerBox.visible = showPower;
        if (showPower) {
            this._powerSummaryLabel.set_text(this._power.summary || "");
            for (const mode of POWER_MODES) {
                this._setButtonState(
                    this._batteryPowerButtons[mode.key],
                    !this._pending,
                    mode.key === this._power.battery
                );
                this._setButtonState(
                    this._acPowerButtons[mode.key],
                    !this._pending,
                    mode.key === this._power.ac
                );
            }
        }

        if (this._pending || this._message) {
            this._messageLabel.set_text(this._pending ? "Applying setting…" : this._message);
            this._messageLabel.show();
        } else {
            this._messageLabel.hide();
        }

        this._tempsBox.destroy_all_children();
        if (this._temperatures.length > 0) {
            this._tempsBox.add_child(this._makeLabel("Temperatures", "omnibook-heading", false));
            for (let i = 0; i < this._temperatures.length; i += 2) {
                const row = this._makeEqualRow(12);
                for (let j = i; j < i + 2; j++) {
                    if (j < this._temperatures.length) {
                        const sensor = this._temperatures[j];
                        const cell = new St.BoxLayout({ style_class: "omnibook-temp-cell", x_expand: true });
                        const name = this._makeLabel(this._sensorName(sensor), "omnibook-text", false);
                        name.x_expand = true;
                        const value = this._makeLabel(`${Math.round(sensor.temperature)} °C`, "omnibook-text", false);
                        cell.add_child(name);
                        cell.add_child(value);
                        row.add_child(cell);
                    } else {
                        row.add_child(new St.Widget({ x_expand: true }));
                    }
                }
                this._tempsBox.add_child(row);
            }
            this._tempsBox.show();
        } else {
            this._tempsBox.hide();
        }
    }
}

function main(metadata, orientation, panelHeight, instanceId) {
    return new OmnibookThermalApplet(metadata, orientation, panelHeight, instanceId);
}
