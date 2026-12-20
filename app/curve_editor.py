import json
import sys

try:
    from PySide6.QtCore import QProcess, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QComboBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout,
        QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget, QVBoxLayout,
    )
except ImportError:
    from PyQt6.QtCore import QProcess, QTimer
    from PyQt6.QtGui import QIcon
    from PyQt6.QtWidgets import (
        QAbstractItemView, QApplication, QComboBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout,
        QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget, QVBoxLayout,
    )


from curve_control import (
    BASE, KEYS, LOW_RPM_TEMP_LIMIT, MAX_RPM, MIN_RPM,
    check_profiles, load_config, load_status, read_hp_mode,
)
from display_vrr import (
    VRR_POLICIES as DISPLAY_VRR_POLICIES,
    VRR_POLICY_LABELS as DISPLAY_VRR_LABELS,
    status as display_vrr_status,
)
from power_mode import LABELS as POWER_LABELS, PROFILES as POWER_PROFILES, status as power_mode_status
from screen_awake import (
    MODE_LABELS as AWAKE_LABELS,
    MODE_ORDER as AWAKE_MODES,
    status as screen_awake_status,
)
from status_text import charge_decision, charge_summary, fan_decision
from temperature_status import readings
from battery_limit import status as battery_limit_status

LABELS = {"auto": "Automatic", "quiet": "Quiet", "balanced": "Balanced",
          "cool": "Cool", "performance": "Performance"}


class _PointSpinBox(QSpinBox):
    def __init__(self, on_focus):
        super().__init__()
        self._on_focus = on_focus

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._on_focus(self)


class CurveEditor(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("HP Fan Curves")
        self.setWindowIcon(QIcon.fromTheme("temperature-symbolic"))
        self.resize(480, 460)
        startup_error = ""
        try:
            config = load_config()
        except (OSError, ValueError, KeyError, TypeError) as error:
            config = json.loads((BASE / "curves.json").read_text())
            startup_error = f"Loaded default curves because saved config failed: {error}"
        self.profiles = config["profiles"]
        self.current = config["active"] if config["active"] in KEYS else "balanced"
        self.process = QProcess(self)
        self.pending_charge_save = False
        self._syncing_charge = False

        layout = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.temperatures = QLabel()
        self.temperatures.setWordWrap(True)
        layout.addWidget(self.temperatures)
        self.charge_controls = QGroupBox("Battery charging")
        self.charge_edited = False
        charge_form = QFormLayout(self.charge_controls)
        self.charge_limit = QSpinBox()
        self.charge_limit.setRange(2, 100)
        self.charge_limit.setSuffix("%")
        self.charge_limit.setKeyboardTracking(False)
        self.charge_resume = QSpinBox()
        self.charge_resume.setRange(1, 99)
        self.charge_resume.setSuffix("%")
        self.charge_resume.setKeyboardTracking(False)
        self.charge_limit.valueChanged.connect(self._on_charge_limit_changed)
        self.charge_resume.valueChanged.connect(self._on_charge_resume_changed)
        self.charge_resume.setToolTip("Charging resumes at or below this battery percentage.")
        charge_form.addRow("Custom soft limit stops at", self.charge_limit)
        charge_form.addRow("Resume charging at", self.charge_resume)
        self.charge_status = QLabel()
        self.charge_status.setWordWrap(True)
        charge_form.addRow(self.charge_status)
        charge_actions = QHBoxLayout()
        self.save_charge = QPushButton("Save")
        self.save_charge.clicked.connect(self.save_charge_settings)
        self.battery_limit = QPushButton()
        self.battery_limit.clicked.connect(self.switch_battery_limit)
        self.hold_charge_now = QPushButton("Hold")
        self.hold_charge_now.setToolTip("Disable charging now (stop at current %, resume 5% lower).")
        self.hold_charge_now.clicked.connect(self.hold_charging_now)
        self.preset_79_75 = QPushButton("79–75%")
        self.preset_79_75.setToolTip("Enable soft limit: stop at 79%, resume at 75%.")
        self.preset_79_75.clicked.connect(self.apply_preset_79_75)
        self.hp_battery_limit = QPushButton()
        self.hp_battery_limit.clicked.connect(self.switch_hp_battery_limit)
        charge_actions.addWidget(self.battery_limit)
        charge_actions.addWidget(self.save_charge)
        charge_actions.addWidget(self.hold_charge_now)
        charge_actions.addWidget(self.preset_79_75)
        charge_actions.addStretch()
        charge_actions.addWidget(self.hp_battery_limit)
        charge_form.addRow(charge_actions)
        layout.addWidget(self.charge_controls)

        self.display_controls = QGroupBox("Display && VRR")
        display_layout = QVBoxLayout(self.display_controls)
        self.display_status = QLabel()
        self.display_status.setWordWrap(True)
        display_layout.addWidget(self.display_status)
        display_actions = QHBoxLayout()
        self.display_rates_box = QHBoxLayout()
        self.display_rate_buttons = {}
        self.display_rate_keys = ()
        self.active_display_rate = None
        self.display_vrr_configured = False
        self.vrr_toggle = QPushButton()
        self.vrr_toggle.setCheckable(True)
        self.vrr_toggle.clicked.connect(self.switch_display_vrr)
        display_actions.addLayout(self.display_rates_box)
        display_actions.addStretch()
        display_actions.addWidget(self.vrr_toggle)
        # KDE Plasma (Wayland): Adaptive Sync policy, applied instantly via KScreen.
        self.vrr_policy_label = QLabel("Adaptive Sync")
        display_actions.addWidget(self.vrr_policy_label)
        self.vrr_policy_buttons = {}
        self.active_vrr_policy = None
        for key in DISPLAY_VRR_POLICIES:
            btn = QPushButton(DISPLAY_VRR_LABELS[key])
            btn.setCheckable(True)
            btn.clicked.connect(lambda checked, policy=key: self.select_vrr_policy(policy))
            self.vrr_policy_buttons[key] = btn
            display_actions.addWidget(btn)
        display_layout.addLayout(display_actions)
        self.awake_row = QHBoxLayout()
        self.awake_label = QLabel("Keep screen on")
        self.awake_row.addWidget(self.awake_label)
        self.awake_buttons = {}
        self.active_awake_mode = "off"
        for key in AWAKE_MODES:
            btn = QPushButton(AWAKE_LABELS[key])
            btn.setCheckable(True)
            btn.clicked.connect(lambda checked, mode=key: self.select_screen_awake(mode))
            self.awake_buttons[key] = btn
            self.awake_row.addWidget(btn)
        display_layout.addLayout(self.awake_row)
        self.awake_panel_row = QHBoxLayout()
        self.awake_panel_label = QLabel("OLED panel")
        self.awake_panel_row.addWidget(self.awake_panel_label)
        self.awake_panel_buttons = {}
        self.active_awake_oled_off = False
        for key, label, tip in (
            ("keep-bright", "Keep Bright", "Keep the OLED panel lit while awake."),
            ("oled-off", "OLED Off (60s)", "Keep Linux & audio awake; dim OLED at 40s, turn panel off at 60s."),
        ):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda checked, p=key: self.select_awake_panel(p))
            self.awake_panel_buttons[key] = btn
            self.awake_panel_row.addWidget(btn)
        display_layout.addLayout(self.awake_panel_row)
        self.display_controls.setVisible(False)
        layout.addWidget(self.display_controls)

        self.power_controls = QGroupBox("Power mode (Auto AC / Battery)")
        power_form = QFormLayout(self.power_controls)
        self.power_status = QLabel()
        self.power_status.setWordWrap(True)
        power_form.addRow(self.power_status)
        self.battery_power_buttons = {}
        self.ac_power_buttons = {}
        self.active_battery_power = None
        self.active_ac_power = None
        bat_power_row = QHBoxLayout()
        ac_power_row = QHBoxLayout()
        for key in POWER_PROFILES:
            bat_btn = QPushButton(POWER_LABELS[key])
            bat_btn.setCheckable(True)
            bat_btn.clicked.connect(lambda checked, p=key: self.select_power_mode("battery", p))
            self.battery_power_buttons[key] = bat_btn
            bat_power_row.addWidget(bat_btn)
            ac_btn = QPushButton(POWER_LABELS[key])
            ac_btn.setCheckable(True)
            ac_btn.clicked.connect(lambda checked, p=key: self.select_power_mode("ac", p))
            self.ac_power_buttons[key] = ac_btn
            ac_power_row.addWidget(ac_btn)
        power_form.addRow("On Battery", bat_power_row)
        power_form.addRow("Plugged in", ac_power_row)
        self.power_controls.setVisible(False)
        layout.addWidget(self.power_controls)

        hp_row = QHBoxLayout()
        self.hp_modes = {}
        self.active_hp_mode = None
        for key in KEYS:
            button = QPushButton(LABELS[key])
            button.setCheckable(True)
            button.clicked.connect(lambda checked, name=key: self.select_hp_mode(name))
            self.hp_modes[key] = button
            hp_row.addWidget(button)
        layout.addWidget(QLabel("HP firmware modes"))
        layout.addLayout(hp_row)

        profile_row = QHBoxLayout()
        profile_label = QLabel("&Curve")
        self.profile = QComboBox()
        profile_label.setBuddy(self.profile)
        for key in KEYS:
            self.profile.addItem(LABELS[key], key)
        self.profile.setCurrentIndex(KEYS.index(self.current))
        profile_row.addWidget(profile_label)
        profile_row.addWidget(self.profile, 1)
        layout.addLayout(profile_row)

        self.points = QTableWidget(0, 2)
        self.points.setHorizontalHeaderLabels(["CPU temperature (°C)", "Target fan speed (RPM)"])
        self.points.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.points.verticalHeader().hide()
        self.points.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.points.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        layout.addWidget(self.points, 1)

        point_actions = QHBoxLayout()
        self.add = QPushButton("&Add Point")
        self.remove = QPushButton("&Remove Point")
        self.add.clicked.connect(self.add_point)
        self.remove.clicked.connect(self.remove_point)
        self.points.itemSelectionChanged.connect(self.update_point_actions)
        point_actions.addWidget(self.add)
        point_actions.addWidget(self.remove)
        point_actions.addStretch()
        layout.addLayout(point_actions)

        self.message = QLabel(startup_error or "Below the first point, HP controls the fan. "
                              "0 RPM requests fan-off.")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

        actions = QHBoxLayout()
        self.fan_boost = QPushButton()
        self.fan_boost.clicked.connect(lambda: self.command("stop-boost" if load_status().get("boost") else "boost"))
        self.automatic = QPushButton("Use &Automatic")
        self.save = QPushButton("&Save Curves")
        self.apply = QPushButton("Save and &Apply")
        self.automatic.clicked.connect(lambda: self.command("select", "auto"))
        self.save.clicked.connect(lambda: self.save_profiles(False))
        self.apply.clicked.connect(lambda: self.save_profiles(True))
        for button in (self.fan_boost, self.automatic, self.save, self.apply):
            actions.addWidget(button)
        layout.addLayout(actions)

        self.profile.currentIndexChanged.connect(self.change_profile)
        self.process.finished.connect(self.command_finished)
        self.process.errorOccurred.connect(self.command_error)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.show_points()
        self.refresh()

    def values(self):
        rows = []
        for row in range(self.points.rowCount()):
            pair = []
            for column in range(2):
                field = self.points.cellWidget(row, column)
                field.interpretText()
                pair.append(field.value())
            rows.append(pair)
        return rows

    def select_widget_row(self, widget):
        for row in range(self.points.rowCount()):
            if (self.points.cellWidget(row, 0) is widget or
                    self.points.cellWidget(row, 1) is widget):
                self.points.selectRow(row)
                self.update_point_actions()
                return

    def add_row(self, temperature, rpm):
        row = self.points.rowCount()
        self.points.insertRow(row)
        for column, value, limits, step in (
            (0, temperature, (30, 82), 1), (1, rpm, (MIN_RPM, MAX_RPM), 50),
        ):
            field = _PointSpinBox(self.select_widget_row)
            field.setRange(*limits)
            field.setSingleStep(step)
            field.setValue(value)
            field.setKeyboardTracking(False)
            self.points.setCellWidget(row, column, field)

    def show_points(self):
        self.points.setRowCount(0)
        for temperature, rpm in self.profiles[self.current]:
            self.add_row(temperature, rpm)
        self.update_point_actions()

    def change_profile(self, _index):
        self.profiles[self.current] = self.values()
        self.current = self.profile.currentData()
        self.show_points()

    def add_point(self):
        points = self.values()
        for position, (first, second) in enumerate(zip(points, points[1:])):
            if second[0] - first[0] > 1:
                points.insert(position + 1, [(first[0] + second[0]) // 2, first[1]])
                break
        else:
            if points[-1][0] >= 82:
                self.message.setText("Make room between two temperatures before adding a point.")
                return
            points.append([min(82, points[-1][0] + 3), points[-1][1]])
        self.profiles[self.current] = points
        self.show_points()

    def remove_point(self):
        row = self.points.currentRow()
        if row >= 0 and self.points.rowCount() > 2:
            self.points.removeRow(row)
        self.update_point_actions()

    def update_point_actions(self):
        self.add.setEnabled(self.points.rowCount() < 12)
        self.remove.setEnabled(self.points.rowCount() > 2 and self.points.currentRow() >= 0)

    def _on_charge_limit_changed(self, value):
        self.charge_resume.setMaximum(value - 1)
        if not self._syncing_charge:
            self.charge_edited = True

    def _on_charge_resume_changed(self, _value):
        if not self._syncing_charge:
            self.charge_edited = True

    def refresh(self):
        value = load_status()
        running = bool(value)
        busy = self.process.state() != QProcess.ProcessState.NotRunning
        battery = battery_limit_status()
        has_battery_service = battery.get("service_active") is True
        native = battery.get("native_limit")
        show_charge_controls = (has_battery_service or native is not None
                                or bool(battery.get("battery_status")))
        self.charge_controls.setVisible(show_charge_controls)
        if show_charge_controls:
            limit, hysteresis = battery["limit"], battery["hysteresis"]
            if has_battery_service and not self.charge_edited:
                self._syncing_charge = True
                self.charge_limit.setValue(limit)
                self.charge_resume.setMaximum(limit - 1)
                self.charge_resume.setValue(limit - hysteresis)
                self._syncing_charge = False
            self.charge_limit.setEnabled(has_battery_service and not busy)
            self.charge_resume.setEnabled(has_battery_service and not busy)
            self.save_charge.setEnabled(has_battery_service and not busy)
            self.battery_limit.setEnabled(has_battery_service and not busy)
            self.battery_limit.setText("Disable Limit" if battery["enabled"] else
                                       "Enable Limit")
            capacity = battery.get("capacity")
            can_hold = isinstance(capacity, int) and capacity >= 2
            self.hold_charge_now.setEnabled(has_battery_service and not busy and can_hold)
            self.preset_79_75.setEnabled(has_battery_service and not busy)
            self.hp_battery_limit.setVisible(native is not None)
            self.hp_battery_limit.setEnabled(not busy and native in ("on", "off"))
            self.hp_battery_limit.setText({
                "on": "HP hard 80% limit · On", "off": "HP hard 80% limit · Off",
            }.get(native, "HP hard 80% limit · Unverified"))
            lines = [charge_summary(battery), charge_decision(battery)]
            if has_battery_service:
                lines.append(f"Soft limit thresholds: stop at {limit}%, resume at {limit - hysteresis}%")
            self.charge_status.setText("\n".join(lines))
        if not has_battery_service:
            self.charge_edited = False
        display = display_vrr_status()
        awake = screen_awake_status()
        show_display = display.get("available") is True
        show_awake = awake.get("available") is True
        self.display_controls.setVisible(show_display or show_awake)
        if show_display or show_awake:
            if show_display:
                rates = tuple(display.get("rates") or ())
                if rates != self.display_rate_keys:
                    while self.display_rates_box.count():
                        item = self.display_rates_box.takeAt(0)
                        widget = item.widget()
                        if widget is not None:
                            widget.deleteLater()
                    self.display_rate_buttons = {}
                    for rate in rates:
                        button = QPushButton(f"{rate} Hz")
                        button.setCheckable(True)
                        button.clicked.connect(lambda checked, hz=rate: self.select_display_rate(hz))
                        self.display_rate_buttons[rate] = button
                        self.display_rates_box.addWidget(button)
                    self.display_rate_keys = rates
                self.active_display_rate = display.get("rate")
                for rate, button in self.display_rate_buttons.items():
                    button.setVisible(True)
                    button.setEnabled(not busy)
                    button.setChecked(rate == self.active_display_rate)
                self.display_vrr_configured = bool(display.get("vrr_configured"))
                kscreen = display.get("backend") == "kscreen"
                capable = bool(display.get("vrr_capable"))
                self.vrr_toggle.setVisible(not kscreen)
                if not kscreen:
                    toggle_supported = display.get("vrr_toggle", True) is not False
                    self.vrr_toggle.setEnabled(not busy and capable and toggle_supported)
                    self.vrr_toggle.setChecked(self.display_vrr_configured)
                    self.vrr_toggle.setText("Forced VRR · On" if self.display_vrr_configured else "Forced VRR · Off")
                    if not capable:
                        self.vrr_toggle.setToolTip("Panel does not report VRR capability.")
                    elif not toggle_supported:
                        self.vrr_toggle.setToolTip(
                            "On NixOS, set Option \"VariableRefresh\" \"true\" in "
                            "services.xserver.deviceSection."
                        )
                    else:
                        self.vrr_toggle.setToolTip("")
                self.active_vrr_policy = display.get("vrr_policy") if kscreen else None
                policies = display.get("vrr_policies") or ()
                self.vrr_policy_label.setVisible(kscreen)
                for key, button in self.vrr_policy_buttons.items():
                    button.setVisible(kscreen)
                    button.setEnabled(not busy and capable and key in policies)
                    button.setChecked(key == self.active_vrr_policy)
                    button.setToolTip("" if capable else "Display does not report Adaptive Sync.")
            else:
                for button in self.display_rate_buttons.values():
                    button.setVisible(False)
                self.vrr_toggle.setVisible(False)
                self.vrr_policy_label.setVisible(False)
                for button in self.vrr_policy_buttons.values():
                    button.setVisible(False)
            self.awake_label.setVisible(show_awake)
            self.active_awake_mode = awake.get("mode", "off") if awake.get("active") else "off"
            for key, button in self.awake_buttons.items():
                button.setVisible(show_awake)
                button.setEnabled(not busy)
                button.setChecked(key == self.active_awake_mode)
            self.awake_panel_label.setVisible(show_awake)
            self.active_awake_oled_off = bool(awake.get("oled_off"))
            for key, button in self.awake_panel_buttons.items():
                button.setVisible(show_awake)
                button.setEnabled(not busy)
                button.setChecked((key == "oled-off") == self.active_awake_oled_off)
            status_lines = []
            if show_display:
                status_lines.append(display["summary"])
                decision = display["decision"]
                if show_awake and awake.get("decision"):
                    decision = f'{decision} {awake["decision"]}'
                status_lines.append(decision)
            elif show_awake:
                status_lines.append(awake.get("decision") or "Keep screen on is off.")
            self.display_status.setText("\n".join(status_lines))
        power = power_mode_status()
        show_power = power.get("available") is True
        self.power_controls.setVisible(show_power)
        if show_power:
            self.active_battery_power = power.get("battery")
            self.active_ac_power = power.get("ac")
            for key, button in self.battery_power_buttons.items():
                button.setEnabled(not busy)
                button.setChecked(key == self.active_battery_power)
            for key, button in self.ac_power_buttons.items():
                button.setEnabled(not busy)
                button.setChecked(key == self.active_ac_power)
            self.power_status.setText(f'{power["summary"]}\n{power["decision"]}')
        for button in (self.fan_boost, self.automatic, self.save, self.apply):
            button.setEnabled(running and not busy)
        self.fan_boost.setText("End Fan Boost" if value.get("boost") else "Fan Boost (30 s)")
        names = {"cpu": "CPU", "gpu": "GPU", "ssd": "SSD", "system": "System", "wifi": "Wi-Fi"}
        temperatures = []
        for sensor in readings():
            name = names.get(sensor["kind"], "")
            if sensor["label"]:
                name = f'{name} ({sensor["label"]})' if name else sensor["label"]
            temperatures.append(f'{name} {sensor["temperature"]:.0f}°C')
        self.temperatures.setText("  ·  ".join(temperatures))
        hp_mode, choices = read_hp_mode()
        self.active_hp_mode = hp_mode
        for key, button in self.hp_modes.items():
            button.setEnabled(not busy and key in choices)
            button.setChecked(key == hp_mode)
            button.setToolTip("" if choices else "Requires an HP driver that exposes firmware modes.")
        if not running:
            self.status.setText("Background fan control is inactive. Start omnibook-fan-curves.service.")
            return
        temperature = "—" if value.get("temperature") is None else f'{value["temperature"]:.0f}°C'
        rpm = "—" if value.get("rpm") is None else f'{value["rpm"]:,} RPM'
        profile_label = LABELS.get(value.get("profile"), "Unknown")
        self.status.setText(f'{profile_label}   ·   {temperature}   ·   {rpm}\n{fan_decision(value)}')

    def select_hp_mode(self, mode):
        for key, button in self.hp_modes.items():
            button.setChecked(key == self.active_hp_mode)
        if mode != self.active_hp_mode:
            self.command("hp-mode", mode)

    def command(self, operation, argument=None):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        arguments = [str(BASE / "curve_control.py"), operation]
        if argument is not None:
            arguments.append(argument)
        self.pending_charge_save = False
        self.process.start(str(BASE / "curve-python"), arguments)
        self.message.setText("Applying fan setting…")
        self.refresh()

    def save_charge_settings(self):
        self.charge_limit.interpretText()
        self.charge_resume.interpretText()
        limit = self.charge_limit.value()
        resume = min(self.charge_resume.value(), limit - 1)
        self.pending_charge_save = True
        self.battery_command("set", str(limit), str(limit - resume))

    def switch_battery_limit(self):
        self.pending_charge_save = False
        self.battery_command("disable" if battery_limit_status()["enabled"] else "enable")

    def hold_charging_now(self):
        self.pending_charge_save = True
        self.battery_command("hold-now")

    def apply_preset_79_75(self):
        self.pending_charge_save = True
        self.battery_command("set-enable", "79", "4")

    def switch_hp_battery_limit(self):
        native = battery_limit_status()["native_limit"]
        if native in ("on", "off"):
            self.pending_charge_save = False
            self.battery_command("native-disable" if native == "on" else "native-enable")

    def battery_command(self, *operations):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.process.start(str(BASE / "curve-python"),
                           [str(BASE / "battery_limit.py"), *operations])
        self.message.setText("Applying charging setting…")
        self.refresh()

    def select_display_rate(self, rate):
        for hz, button in self.display_rate_buttons.items():
            button.setChecked(hz == self.active_display_rate)
        if rate != self.active_display_rate:
            self.display_command("rate", str(rate))

    def switch_display_vrr(self):
        self.vrr_toggle.setChecked(self.display_vrr_configured)
        self.display_command("vrr-disable" if self.display_vrr_configured else "vrr-enable")

    def select_vrr_policy(self, policy):
        for key, button in self.vrr_policy_buttons.items():
            button.setChecked(key == self.active_vrr_policy)
        if policy != self.active_vrr_policy:
            self.display_command("vrr-policy", policy)

    def display_command(self, *operations):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.pending_charge_save = False
        self.process.start(str(BASE / "curve-python"),
                           [str(BASE / "display_vrr.py"), *operations])
        self.message.setText("Applying display setting…")
        self.refresh()

    def select_screen_awake(self, mode):
        for key, button in self.awake_buttons.items():
            button.setChecked(key == self.active_awake_mode)
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.pending_charge_save = False
        self.process.start(str(BASE / "curve-python"),
                           [str(BASE / "screen_awake.py"), "set", mode])
        self.message.setText("Updating Keep Screen On…")
        self.refresh()

    def select_awake_panel(self, panel_mode):
        for key, button in self.awake_panel_buttons.items():
            button.setChecked((key == "oled-off") == self.active_awake_oled_off)
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.pending_charge_save = False
        self.process.start(str(BASE / "curve-python"),
                           [str(BASE / "screen_awake.py"), "panel", panel_mode])
        self.message.setText("Updating OLED panel mode…")
        self.refresh()

    def select_power_mode(self, target, profile):
        buttons = self.battery_power_buttons if target == "battery" else self.ac_power_buttons
        current = self.active_battery_power if target == "battery" else self.active_ac_power
        for key, button in buttons.items():
            button.setChecked(key == current)
        if profile != current:
            if self.process.state() != QProcess.ProcessState.NotRunning:
                return
            self.pending_charge_save = False
            self.process.start(str(BASE / "curve-python"),
                               [str(BASE / "power_mode.py"), f"set-{target}", profile])
            self.message.setText("Applying power mode…")
            self.refresh()

    def save_profiles(self, apply):
        self.profiles[self.current] = self.values()
        try:
            check_profiles(self.profiles)
        except ValueError as error:
            self.message.setText(str(error))
            return
        self.command("save-select" if apply else "save",
                     json.dumps({"profiles": self.profiles, "active": self.current}))

    def command_error(self, _error):
        self.pending_charge_save = False
        self.message.setText(self.process.errorString())
        self.refresh()

    def command_finished(self, code, _status):
        error = self.process.readAllStandardError().data().decode(errors="replace").strip()
        if code == 0 and self.pending_charge_save:
            self.charge_edited = False
        self.pending_charge_save = False
        self.message.setText("Updated." if code == 0 else
                             error or "Could not apply the change.")
        self.refresh()


if __name__ == "__main__":
    app = QApplication(sys.argv[:1])
    window = CurveEditor()
    window.show()
    if "--check" in sys.argv:
        QTimer.singleShot(0, app.quit)
    sys.exit(app.exec())
