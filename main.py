"""AirPods KDE Controller — GUI entry point, tray integration, settings, and IPC.

System resources managed by this module:
- Application icon resource: system theme icon for `APP_ID` with fallback to `airpods.svg`.
- System tray icon (`QSystemTrayIcon`) for background running, tooltips, and quick mode switching.
- Persistent user settings (`QSettings` -> `~/.config/AirPods KDE Controller/AirPods Manager.conf`)
  storing listening mode per MAC, window geometry, and user preferences.
- Single-instance local IPC socket (`QLocalServer` / `QLocalSocket`) at
  `$XDG_RUNTIME_DIR/airpods-kde-controller-<uid>` supporting window raise and CLI mode commands.
"""

import argparse
import html
import os
import re
import sys
from pathlib import Path

from PySide6.QtCore import QByteArray, QSettings, QStandardPaths, QTimer
from PySide6.QtGui import QAction, QActionGroup, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from bluetooth import BLEBatteryWatcher, L2CAPClient, list_paired_devices
from desktop import (
    MPRISController,
    is_autostart_enabled,
    send_desktop_notification,
    set_autostart_enabled,
)
from protocol import (
    CONVERSATION_PACKETS,
    EAR_IN_EAR,
    EAR_OUT_OF_EAR,
    MODE_NAMES,
    MODE_PACKETS,
    POD_CASE,
    POD_LEFT,
    POD_RIGHT,
    STATUS_CHARGING,
    STATUS_DISCHARGING,
    STATUS_DISCONNECTED,
)

APP_ID = "io.github.TincaFlorin.AirPodsManager"
ICON_PATH = Path(__file__).resolve().parent / "airpods.svg"
SINGLE_INSTANCE_TIMEOUT_MS = 200
LOW_BATTERY_THRESHOLD = 20
LOW_BATTERY_RESET_THRESHOLD = 25
MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
MODE_ORDER = list(MODE_PACKETS.keys())
MODE_LOOKUP = {name.lower(): name for name in MODE_ORDER}

POD_LABELS = {
    POD_LEFT: "Left",
    POD_RIGHT: "Right",
    POD_CASE: "Case",
}

PROGRESS_BAR_STYLE_DEFAULT = (
    "QProgressBar { border: 1px solid rgba(128,128,128,0.35); border-radius: 4px; "
    "background: rgba(128,128,128,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #3b82f6; border-radius: 3px; }"
)
PROGRESS_BAR_STYLE_CHARGING = (
    "QProgressBar { border: 1px solid rgba(34,197,94,0.5); border-radius: 4px; "
    "background: rgba(34,197,94,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #22c55e; border-radius: 3px; }"
)
PROGRESS_BAR_STYLE_LOW = (
    "QProgressBar { border: 1px solid rgba(239,68,68,0.5); border-radius: 4px; "
    "background: rgba(239,68,68,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #ef4444; border-radius: 3px; }"
)


class AirPodsManager(QWidget):
    """Main window for selecting AirPods, switching modes, and monitoring battery."""

    def __init__(self, initial_mode: str | None = None):
        super().__init__()
        self._app_icon = self._load_app_icon()
        self.setWindowIcon(self._app_icon)
        self.setWindowTitle("AirPods KDE Controller")

        # Resource: INI config in ~/.config/AirPods KDE Controller/AirPods Manager.conf
        self.settings = QSettings("AirPods KDE Controller", "AirPods Manager")
        self._has_battery = False
        self._last_case: tuple[int, int] | None = None
        self._last_pods: dict[int, tuple[int, int]] = {}
        self._last_battery_is_ble = False
        self._current_mode: str | None = None
        self._pending_cli_mode = initial_mode
        self._last_ears: tuple[int, int] | None = None
        self._low_notified: set[int] = set()
        self._quitting = False
        self.default_mac = "04:9D:05:F1:33:3E"  # Fallback MAC if device discovery yields none

        self.mpris = MPRISController()

        # Transport & discovery helpers (parented to self for Qt lifetime management)
        self.l2cap = L2CAPClient(self)
        self.l2cap.connected.connect(self._on_l2cap_connected)
        self.l2cap.disconnected.connect(self._on_l2cap_disconnected)
        self.l2cap.status_changed.connect(self._on_status_changed)
        self.l2cap.battery_received.connect(lambda pods: self._update_battery(pods, is_ble=False))
        self.l2cap.mode_received.connect(lambda mode: self._set_active_mode(mode, persist=True))
        self.l2cap.ear_detection_received.connect(self._on_ear_detection)
        self.l2cap.conversation_awareness_received.connect(self._on_conversation_awareness)

        self.ble_watcher = BLEBatteryWatcher(self)
        self.ble_watcher.battery_received.connect(self._on_ble_battery)

        self._build_ui()
        self.tray: QSystemTrayIcon | None = None
        self._tray_mode_actions: dict[str, QAction] = {}
        self._tray_conv_action: QAction | None = None
        self._tray_toggle_action: QAction | None = None
        self._setup_tray()

        self._restore_geometry()
        self.refresh_devices()
        self._load_saved_mode()

        QTimer.singleShot(0, self.connect_pods)
        QTimer.singleShot(0, self.ble_watcher.start)

    @staticmethod
    def _load_app_icon() -> QIcon:
        """Load the desktop theme icon for APP_ID, falling back to the local SVG asset."""
        icon = QIcon.fromTheme(APP_ID)
        if icon.isNull() and ICON_PATH.exists():
            icon = QIcon(str(ICON_PATH))
        return icon

    def _build_ui(self) -> None:
        """Construct the device selector, battery cards, listening-mode buttons, and options."""
        layout = QVBoxLayout(self)

        conn_row = QHBoxLayout()
        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(240)
        self.device_combo.activated.connect(self._on_device_selected)

        btn_refresh = QPushButton("↻")
        btn_refresh.setToolTip("Refresh Bluetooth devices")
        btn_refresh.setFixedWidth(32)
        btn_refresh.clicked.connect(self.refresh_devices)

        btn_conn = QPushButton("Connect")
        btn_conn.clicked.connect(lambda: self.connect_pods(force=True))

        conn_row.addWidget(self.device_combo, 1)
        conn_row.addWidget(btn_refresh)
        conn_row.addWidget(btn_conn)
        layout.addLayout(conn_row)

        self.batt_lbl = QLabel("Battery: Disconnected")
        layout.addWidget(self.batt_lbl)

        self._pod_bars: dict[int, QProgressBar] = {}
        self._pod_labels: dict[int, QLabel] = {}
        cards_row = QHBoxLayout()
        for pod_id, title in POD_LABELS.items():
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(8, 6, 8, 6)
            card_layout.setSpacing(4)

            title_lbl = QLabel(title)
            title_lbl.setStyleSheet("font-weight: bold;")
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
            val_lbl = QLabel("—")

            card_layout.addWidget(title_lbl)
            card_layout.addWidget(bar)
            card_layout.addWidget(val_lbl)
            cards_row.addWidget(card, 1)

            self._pod_bars[pod_id] = bar
            self._pod_labels[pod_id] = val_lbl
        layout.addLayout(cards_row)

        self.mode_lbl = QLabel("Mode: —")
        layout.addWidget(self.mode_lbl)

        self.mode_buttons: dict[str, QPushButton] = {}
        mode_row = QHBoxLayout()
        for name in MODE_ORDER:
            btn = QPushButton(name)
            btn.setCheckable(True)
            btn.setStyleSheet(
                "QPushButton:checked { font-weight: bold; border: 1px solid #3b82f6; "
                "background-color: rgba(59, 130, 246, 0.25); }"
            )
            btn.clicked.connect(lambda _, m=name: self._select_mode(m))
            self.mode_buttons[name] = btn
            mode_row.addWidget(btn)
        layout.addLayout(mode_row)

        opts_row_1 = QHBoxLayout()
        self.conv_chk = QCheckBox("Conversation Awareness")
        self.conv_chk.clicked.connect(self._toggle_conversation_awareness)
        self.autopause_chk = QCheckBox("Auto-pause on ear removal")
        self.autopause_chk.setChecked(self._read_bool_setting("prefs/auto_pause", True))
        self.autopause_chk.toggled.connect(lambda v: self._write_bool_setting("prefs/auto_pause", v))
        opts_row_1.addWidget(self.conv_chk)
        opts_row_1.addWidget(self.autopause_chk)
        layout.addLayout(opts_row_1)

        opts_row_2 = QHBoxLayout()
        self.low_batt_chk = QCheckBox("Low battery alerts (≤20%)")
        self.low_batt_chk.setChecked(self._read_bool_setting("prefs/low_battery_alerts", True))
        self.low_batt_chk.toggled.connect(
            lambda v: self._write_bool_setting("prefs/low_battery_alerts", v)
        )
        self.autostart_chk = QCheckBox("Start on login")
        self.autostart_chk.setChecked(is_autostart_enabled())
        self.autostart_chk.toggled.connect(self._on_autostart_toggled)
        opts_row_2.addWidget(self.low_batt_chk)
        opts_row_2.addWidget(self.autostart_chk)
        layout.addLayout(opts_row_2)

    def _setup_tray(self) -> None:
        """Create the system tray icon and quick-control menu when supported by the desktop."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        self.tray = QSystemTrayIcon(self._app_icon, self)
        menu = QMenu(self)

        mode_group = QActionGroup(menu)
        mode_group.setExclusive(True)
        for name in MODE_ORDER:
            act = QAction(name, menu)
            act.setCheckable(True)
            act.triggered.connect(lambda _, m=name: self._select_mode(m))
            mode_group.addAction(act)
            menu.addAction(act)
            self._tray_mode_actions[name] = act

        menu.addSeparator()
        self._tray_conv_action = QAction("Conversation Awareness", menu)
        self._tray_conv_action.setCheckable(True)
        self._tray_conv_action.triggered.connect(self._toggle_conversation_awareness)
        menu.addAction(self._tray_conv_action)

        menu.addSeparator()
        self._tray_toggle_action = QAction("Hide Window", menu)
        self._tray_toggle_action.triggered.connect(self._toggle_window_visibility)
        menu.addAction(self._tray_toggle_action)

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.quit_application)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        self._update_tray_tooltip()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_window_visibility()

    def _toggle_window_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.show_and_raise()
        self._sync_tray_toggle_label()

    def show_and_raise(self) -> None:
        """Show, unminimize, and focus the main window."""
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._sync_tray_toggle_label()

    def _sync_tray_toggle_label(self) -> None:
        if self._tray_toggle_action is not None:
            self._tray_toggle_action.setText(
                "Hide Window" if (self.isVisible() and not self.isMinimized()) else "Show Window"
            )

    def _update_tray_tooltip(self) -> None:
        if self.tray is None:
            return
        mode_text = self._current_mode or "—"
        if self._last_pods:
            parts = []
            for pod_id, label in ((POD_LEFT, "L"), (POD_RIGHT, "R"), (POD_CASE, "Case")):
                entry = self._last_pods.get(pod_id)
                if entry and entry[1] != STATUS_DISCONNECTED and entry[0] <= 100:
                    bolt = " ⚡" if entry[1] == STATUS_CHARGING else ""
                    parts.append(f"{label}: {entry[0]}%{bolt}")
                else:
                    parts.append(f"{label}: —")
            batt_text = " | ".join(parts)
        else:
            batt_text = self.batt_lbl.text()
        self.tray.setToolTip(f"AirPods Manager ({mode_text})\n{batt_text}")

    def _read_bool_setting(self, key: str, default: bool) -> bool:
        val = self.settings.value(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.lower() in ("1", "true", "yes", "on")
        return bool(val)

    def _write_bool_setting(self, key: str, value: bool) -> None:
        self.settings.setValue(key, value)
        self.settings.sync()

    def _restore_geometry(self) -> None:
        geom = self.settings.value("ui/geometry")
        if isinstance(geom, QByteArray) and not geom.isEmpty():
            self.restoreGeometry(geom)

    def _save_geometry(self) -> None:
        self.settings.setValue("ui/geometry", self.saveGeometry())
        self.settings.sync()

    def _on_autostart_toggled(self, enabled: bool) -> None:
        set_autostart_enabled(enabled, sys.executable, Path(__file__).resolve(), ICON_PATH)

    def refresh_devices(self) -> None:
        """Populate the device dropdown from paired/known Bluetooth devices."""
        prev_mac = self._selected_mac() if self.device_combo.count() else ""
        devices = list_paired_devices()

        self.device_combo.clear()
        for mac, name in devices:
            self.device_combo.addItem(f"{name} ({mac})", mac)

        if not devices:
            self.device_combo.addItem(self.default_mac, self.default_mac)
        else:
            # Preserve previous selection if present, otherwise auto-select the first AirPods entry
            target_idx = 0
            for idx, (mac, name) in enumerate(devices):
                if prev_mac and mac.lower() == prev_mac.lower():
                    target_idx = idx
                    break
                if not prev_mac and "airpods" in name.lower():
                    target_idx = idx
                    break
            self.device_combo.setCurrentIndex(target_idx)

        if self._selected_mac().lower() != prev_mac.lower() and not self.l2cap.is_connected():
            self._load_saved_mode()

    def _selected_mac(self) -> str:
        """Extract the MAC address from the selected combo item or user-edited text."""
        idx = self.device_combo.currentIndex()
        # Only trust itemData when the user hasn't edited the combo box text away from that item
        if idx >= 0 and self.device_combo.currentText() == self.device_combo.itemText(idx):
            data = self.device_combo.itemData(idx)
            if isinstance(data, str) and data:
                return data
        text = self.device_combo.currentText().strip()
        match = MAC_RE.search(text)
        return match.group(1) if match else text

    def connect_pods(self, force: bool = False) -> None:
        """Connect to the currently selected Bluetooth MAC over L2CAP."""
        mac = self._selected_mac()
        if not mac:
            return
        if not MAC_RE.fullmatch(mac):
            self.l2cap.stop_retries()
            self.batt_lbl.setText("Invalid Bluetooth MAC address")
            self._update_tray_tooltip()
            return
        if force and mac.lower() != self.l2cap.target_mac.lower():
            self._load_saved_mode()
        if force or self.batt_lbl.text() == "Battery: Disconnected":
            self.batt_lbl.setText("Connecting...")
        self.l2cap.connect_to(mac, force=force)

    def _on_l2cap_connected(self) -> None:
        self.ble_watcher.stop()  # L2CAP provides 1% precision, so BLE scanning is not needed
        self._set_active_mode(self._current_mode)
        if self._pending_cli_mode is not None:
            mode = self._pending_cli_mode
            self._pending_cli_mode = None
            QTimer.singleShot(500, lambda m=mode: self._select_mode(m))

    def _on_l2cap_disconnected(self) -> None:
        self._has_battery = False
        self._last_ears = None
        self.mpris.clear()
        self._set_active_mode(self._current_mode)
        self.ble_watcher.start()

    def _on_status_changed(self, text: str) -> None:
        if not self._has_battery:
            self.batt_lbl.setText(html.escape(text))
            self._update_tray_tooltip()

    def _on_ble_battery(self, pods: dict[int, tuple[int, int]]) -> None:
        if not self.l2cap.is_connected():
            self._update_battery(pods, is_ble=True)

    def _on_device_selected(self, _index: int = -1) -> None:
        """Reload the last known mode for the selected device and reconnect."""
        self._load_saved_mode()
        self.connect_pods(force=True)

    @staticmethod
    def _mode_settings_key(mac: str) -> str:
        return f"modes/{mac.upper().replace(':', '_')}"

    def _load_saved_mode(self) -> None:
        """Restore the last known listening mode for the selected device MAC."""
        mac = self._selected_mac()
        saved = self.settings.value(self._mode_settings_key(mac)) if mac else None
        mode = saved if isinstance(saved, str) and saved in MODE_NAMES.values() else None
        self._set_active_mode(mode)

    def _save_mode(self, mode: str) -> None:
        """Persist the active listening mode for the currently selected device MAC."""
        mac = self._selected_mac()
        if not mac:
            return
        key = self._mode_settings_key(mac)
        if self.settings.value(key) != mode:
            self.settings.setValue(key, mode)
            self.settings.sync()

    def _select_mode(self, mode: str) -> None:
        """Send an ANC/listening-mode packet and update the active mode indicator."""
        if mode not in MODE_PACKETS:
            return
        if self.l2cap.send_packet(MODE_PACKETS[mode]):
            self._set_active_mode(mode, persist=True)
        else:
            # Keep button state synced with the last known mode when disconnected
            self._set_active_mode(self._current_mode)

    def cycle_mode(self) -> None:
        """Switch to the next listening mode in `MODE_ORDER`."""
        if self._current_mode in MODE_ORDER:
            next_idx = (MODE_ORDER.index(self._current_mode) + 1) % len(MODE_ORDER)
        else:
            next_idx = 0
        self._select_mode(MODE_ORDER[next_idx])

    def _set_active_mode(self, mode: str | None, persist: bool = False) -> None:
        """Highlight the active listening-mode button, tray item, and mode label."""
        self._current_mode = mode
        if mode is None:
            self.mode_lbl.setText("Mode: —")
        elif not self.l2cap.is_connected():
            self.mode_lbl.setText(f"Mode: {mode} (Last known)")
        else:
            self.mode_lbl.setText(f"Mode: {mode}")

        for name, btn in self.mode_buttons.items():
            btn.setChecked(name == mode)
        for name, act in self._tray_mode_actions.items():
            act.setChecked(name == mode)

        if persist and mode is not None:
            self._save_mode(mode)
        self._update_tray_tooltip()

    def _toggle_conversation_awareness(self, checked: bool) -> None:
        if self.l2cap.send_packet(CONVERSATION_PACKETS[bool(checked)]):
            self._sync_conversation_awareness(bool(checked))
        else:
            self._sync_conversation_awareness(self.conv_chk.isChecked())

    def _on_conversation_awareness(self, enabled: bool) -> None:
        self._sync_conversation_awareness(enabled)

    def _sync_conversation_awareness(self, enabled: bool) -> None:
        self.conv_chk.setChecked(enabled)
        if self._tray_conv_action is not None:
            self._tray_conv_action.setChecked(enabled)

    def _on_ear_detection(self, ears: tuple[int, int]) -> None:
        """Pause active MPRIS2 media when an earbud is removed and resume when replaced."""
        primary, secondary = ears
        both_in = primary == EAR_IN_EAR and secondary == EAR_IN_EAR
        any_in = primary == EAR_IN_EAR or secondary == EAR_IN_EAR

        if self.autopause_chk.isChecked():
            if self._last_ears is None:
                # If AirPods did not emit an initial (0, 0) packet before one bud was removed
                if ears in ((EAR_IN_EAR, EAR_OUT_OF_EAR), (EAR_OUT_OF_EAR, EAR_IN_EAR)):
                    self.mpris.pause_playing()
            else:
                prev_both_in = (
                    self._last_ears[0] == EAR_IN_EAR and self._last_ears[1] == EAR_IN_EAR
                )
                prev_any_in = (
                    self._last_ears[0] == EAR_IN_EAR or self._last_ears[1] == EAR_IN_EAR
                )
                if (prev_both_in and not both_in) or (prev_any_in and not any_in):
                    self.mpris.pause_playing()
                elif (not prev_both_in and both_in) or (not prev_any_in and any_in):
                    self.mpris.resume_paused()
        self._last_ears = ears

    @staticmethod
    def _format_pod_status(name: str, entry: tuple[int, int] | None) -> str:
        """Format battery percentage and charging indicator for a single component."""
        if entry is None:
            return f"{name}: ?%"
        level, status = entry
        if status == STATUS_DISCONNECTED or level > 100:
            return f"{name}: {level}% (Disconnected)" if level <= 100 else f"{name}: Disconnected"
        if status == STATUS_CHARGING:
            return f'{name}: <span style="color: #22c55e;">{level}% ⚡</span>'
        return f"{name}: {level}%"

    def _update_pod_cards(self, pods: dict[int, tuple[int, int]]) -> None:
        for pod_id in POD_LABELS:
            entry = pods.get(pod_id)
            bar = self._pod_bars[pod_id]
            lbl = self._pod_labels[pod_id]
            if entry is None:
                bar.setValue(0)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
                lbl.setText("?%")
                continue
            level, status = entry
            if status == STATUS_DISCONNECTED or level > 100:
                bar.setValue(level if level <= 100 else 0)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
                lbl.setText("Disconnected")
            elif status == STATUS_CHARGING:
                bar.setValue(level)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_CHARGING)
                lbl.setText(f'<span style="color: #22c55e;">{level}% ⚡</span>')
            else:
                bar.setValue(level)
                bar.setStyleSheet(
                    PROGRESS_BAR_STYLE_LOW if level <= LOW_BATTERY_THRESHOLD else PROGRESS_BAR_STYLE_DEFAULT
                )
                lbl.setText(f"{level}%")

    def _check_low_battery(self, pods: dict[int, tuple[int, int]]) -> None:
        """Notify once per pod when discharging at or below `LOW_BATTERY_THRESHOLD`."""
        for pod_id, name in POD_LABELS.items():
            entry = pods.get(pod_id)
            if entry is None:
                continue
            level, status = entry
            if status == STATUS_DISCONNECTED or level > 100:
                continue
            if status == STATUS_CHARGING or level > LOW_BATTERY_RESET_THRESHOLD:
                self._low_notified.discard(pod_id)
                continue
            if level <= LOW_BATTERY_THRESHOLD and pod_id not in self._low_notified:
                self._low_notified.add(pod_id)
                if self.low_batt_chk.isChecked():
                    self._notify("AirPods Low Battery", f"{name} battery is at {level}%.")

    def _notify(self, title: str, body: str) -> None:
        if self.tray is not None and self.tray.isVisible():
            self.tray.showMessage(title, body, self._app_icon, 5000)
        else:
            send_desktop_notification(title, body)

    def _update_battery(self, pods: dict[int, tuple[int, int]], is_ble: bool = False) -> None:
        """Render battery levels for Left, Right, and Case, caching the last known Case level."""
        self._has_battery = True
        self._last_battery_is_ble = is_ble
        case_entry = pods.get(POD_CASE)
        if case_entry is not None and case_entry[1] != STATUS_DISCONNECTED and case_entry[0] <= 100:
            self._last_case = case_entry
        elif self._last_case is not None:
            # The case has no Bluetooth radio of its own; keep its last known level when buds are removed.
            case_entry = (self._last_case[0], STATUS_DISCHARGING)

        resolved_pods = {
            POD_LEFT: pods.get(POD_LEFT),
            POD_RIGHT: pods.get(POD_RIGHT),
            POD_CASE: case_entry,
        }
        self._last_pods = {k: v for k, v in resolved_pods.items() if v is not None}

        parts = [
            self._format_pod_status("L", resolved_pods[POD_LEFT]),
            self._format_pod_status("R", resolved_pods[POD_RIGHT]),
            self._format_pod_status("Case", resolved_pods[POD_CASE]),
        ]
        suffix = " (BLE)" if is_ble else ""
        self.batt_lbl.setText(" | ".join(parts) + suffix)
        self._update_pod_cards(self._last_pods)
        self._check_low_battery(self._last_pods)
        self._update_tray_tooltip()

    def handle_ipc_command(self, cmd: str) -> None:
        """Execute a command received from a secondary CLI invocation over `QLocalServer`."""
        cmd = cmd.strip()
        if cmd.startswith("MODE:"):
            target = MODE_LOOKUP.get(cmd[5:].strip().lower())
            if target:
                self._select_mode(target)
            return
        if cmd == "CYCLE":
            self.cycle_mode()
            return
        self.show_and_raise()

    def _shutdown_resources(self) -> None:
        """Stop Bluetooth timers/sockets, hide tray icon, and persist window geometry."""
        self._save_geometry()
        self.ble_watcher.stop()
        self.l2cap.close()
        if self.tray is not None:
            self.tray.hide()

    def quit_application(self) -> None:
        """Exit the application cleanly from the tray menu."""
        self._quitting = True
        self._shutdown_resources()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:
        """Minimize to the system tray on window close unless explicitly quitting."""
        if not self._quitting and self.tray is not None and self.tray.isVisible():
            self._save_geometry()
            self.hide()
            self._sync_tray_toggle_label()
            event.ignore()
            return
        self._shutdown_resources()
        super().closeEvent(event)


def _handle_ipc_connections(window: AirPodsManager, server: QLocalServer) -> None:
    """Read CLI commands from incoming local-socket connections and dispatch them."""
    while server.hasPendingConnections():
        conn = server.nextPendingConnection()
        if conn is None:
            continue
        conn.waitForReadyRead(50)
        payload = bytes(conn.readAll()).decode("utf-8", errors="replace")
        conn.close()
        commands = [line for line in payload.splitlines() if line.strip()]
        if not commands:
            window.show_and_raise()
        else:
            for cmd in commands:
                window.handle_ipc_command(cmd)


def _single_instance_socket_path() -> str:
    """Return the per-user QLocalServer socket path inside XDG_RUNTIME_DIR."""
    runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    base_name = f"airpods-kde-controller-{os.getuid()}"
    return os.path.join(runtime_dir, base_name) if runtime_dir else base_name


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AirPods KDE Controller")
    parser.add_argument(
        "--mode",
        choices=list(MODE_LOOKUP.keys()),
        type=str.lower,
        help="Switch listening mode (sends via IPC if already running)",
    )
    parser.add_argument(
        "--cycle-mode",
        action="store_true",
        help="Cycle to the next listening mode on the running instance",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Start hidden in the system tray when available",
    )
    args, _unknown = parser.parse_known_args(argv)
    return args


def main() -> int:
    """Start the AirPods Manager GUI, or send IPC commands to the existing instance."""
    args = _parse_args(sys.argv[1:])
    requested_mode = MODE_LOOKUP.get(args.mode) if args.mode else None

    app = QApplication(sys.argv)
    app.setApplicationName("AirPods Manager")
    app.setDesktopFileName(APP_ID)

    # Resource: Local UNIX domain socket used to enforce a single running GUI instance & CLI IPC
    server_name = _single_instance_socket_path()
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(SINGLE_INSTANCE_TIMEOUT_MS):
        if requested_mode:
            probe.write(f"MODE:{requested_mode}\n".encode("utf-8"))
        elif args.cycle_mode:
            probe.write(b"CYCLE\n")
        else:
            probe.write(b"RAISE\n")
        probe.waitForBytesWritten(SINGLE_INSTANCE_TIMEOUT_MS)
        probe.disconnectFromServer()
        return 0

    # Remove any stale socket file left behind by an unclean exit before binding
    QLocalServer.removeServer(server_name)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(server_name):
        print(f"Warning: single-instance IPC disabled ({server.errorString()})", file=sys.stderr)
    else:
        app.aboutToQuit.connect(server.close)

    window = AirPodsManager(initial_mode=requested_mode)
    app.setQuitOnLastWindowClosed(window.tray is None or not window.tray.isVisible())
    app.aboutToQuit.connect(window._shutdown_resources)
    server.newConnection.connect(lambda: _handle_ipc_connections(window, server))

    if args.tray and window.tray is not None and window.tray.isVisible():
        window._sync_tray_toggle_label()
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
