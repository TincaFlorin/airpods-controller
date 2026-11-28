"""AirPods KDE Controller — GUI entry point, settings persistence, and single-instance IPC.

System resources managed by this module:
- Application icon resource: system theme icon for `APP_ID` with fallback to `airpods.svg`.
- Persistent user settings (`QSettings` -> `~/.config/AirPods KDE Controller/AirPods Manager.conf`)
  storing the last known listening mode per Bluetooth MAC address.
- Single-instance local IPC socket (`QLocalServer` / `QLocalSocket`) at
  `$XDG_RUNTIME_DIR/airpods-kde-controller-<uid>` to focus the existing window on relaunch.
"""

import html
import os
import re
import sys
from pathlib import Path

from PySide6.QtCore import QSettings, QStandardPaths, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bluetooth import BLEBatteryWatcher, L2CAPClient, list_paired_devices
from protocol import (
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
MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")


class AirPodsManager(QWidget):
    """Main window for selecting AirPods, switching listening modes, and displaying battery."""

    def __init__(self):
        super().__init__()
        self._init_window_icon()
        self.setWindowTitle("AirPods KDE Controller")

        # Resource: INI config in ~/.config/AirPods KDE Controller/AirPods Manager.conf
        self.settings = QSettings("AirPods KDE Controller", "AirPods Manager")
        self._has_battery = False
        self._last_case: tuple[int, int] | None = None
        self._current_mode: str | None = None
        self.default_mac = "04:9D:05:F1:33:3E"  # Fallback MAC if device discovery yields none

        # Transport & discovery helpers (parented to self for Qt lifetime management)
        self.l2cap = L2CAPClient(self)
        self.l2cap.connected.connect(self._on_l2cap_connected)
        self.l2cap.disconnected.connect(self._on_l2cap_disconnected)
        self.l2cap.status_changed.connect(self._on_status_changed)
        self.l2cap.battery_received.connect(lambda pods: self._update_battery(pods, is_ble=False))
        self.l2cap.mode_received.connect(lambda mode: self._set_active_mode(mode, persist=True))

        self.ble_watcher = BLEBatteryWatcher(self)
        self.ble_watcher.battery_received.connect(self._on_ble_battery)

        self._build_ui()
        self.refresh_devices()
        self._load_saved_mode()

        QTimer.singleShot(0, self.connect_pods)
        QTimer.singleShot(0, self.ble_watcher.start)

    def _init_window_icon(self) -> None:
        """Load the desktop theme icon for APP_ID, falling back to the local SVG asset."""
        icon = QIcon.fromTheme(APP_ID)
        if icon.isNull() and ICON_PATH.exists():
            icon = QIcon(str(ICON_PATH))
        self.setWindowIcon(icon)

    def _build_ui(self) -> None:
        """Construct the device selector, battery label, and listening-mode buttons."""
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

        self.mode_lbl = QLabel("Mode: —")
        layout.addWidget(self.mode_lbl)

        self.mode_buttons: dict[str, QPushButton] = {}
        mode_row = QHBoxLayout()
        for name in MODE_PACKETS:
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

    def refresh_devices(self) -> None:
        """Populate the device dropdown from paired/known Bluetooth devices."""
        prev_mac = self._selected_mac() if self.device_combo.count() else ""
        devices = list_paired_devices()

        self.device_combo.clear()
        for mac, name in devices:
            self.device_combo.addItem(f"{name} ({mac})", mac)

        if not devices:
            self.device_combo.addItem(self.default_mac, self.default_mac)
            return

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
            return
        if force and mac.lower() != self.l2cap.target_mac.lower():
            self._load_saved_mode()
        if force or self.batt_lbl.text() == "Battery: Disconnected":
            self.batt_lbl.setText("Connecting...")
        self.l2cap.connect_to(mac, force=force)

    def _on_l2cap_connected(self) -> None:
        self.ble_watcher.stop()  # L2CAP provides 1% precision, so BLE scanning is not needed
        self._set_active_mode(self._current_mode)

    def _on_l2cap_disconnected(self) -> None:
        self._has_battery = False
        self._set_active_mode(self._current_mode)
        self.ble_watcher.start()

    def _on_status_changed(self, text: str) -> None:
        if not self._has_battery:
            self.batt_lbl.setText(html.escape(text))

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
        if self.l2cap.send_packet(MODE_PACKETS[mode]):
            self._set_active_mode(mode, persist=True)
        else:
            # Keep button state synced with the last known mode when disconnected
            self._set_active_mode(self._current_mode)

    def _set_active_mode(self, mode: str | None, persist: bool = False) -> None:
        """Highlight the active listening-mode button and update the mode label."""
        self._current_mode = mode
        if mode is None:
            self.mode_lbl.setText("Mode: —")
        elif not self.l2cap.is_connected():
            self.mode_lbl.setText(f"Mode: {mode} (Last known)")
        else:
            self.mode_lbl.setText(f"Mode: {mode}")
        for name, btn in self.mode_buttons.items():
            btn.setChecked(name == mode)
        if persist and mode is not None:
            self._save_mode(mode)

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

    def _update_battery(self, pods: dict[int, tuple[int, int]], is_ble: bool = False) -> None:
        """Render battery levels for Left, Right, and Case, caching the last known Case level."""
        self._has_battery = True
        case_entry = pods.get(POD_CASE)
        if case_entry is not None and case_entry[1] != STATUS_DISCONNECTED and case_entry[0] <= 100:
            self._last_case = case_entry
        elif self._last_case is not None:
            # The case has no Bluetooth radio of its own; keep its last known level when buds are removed.
            case_entry = (self._last_case[0], STATUS_DISCHARGING)

        parts = [
            self._format_pod_status("L", pods.get(POD_LEFT)),
            self._format_pod_status("R", pods.get(POD_RIGHT)),
            self._format_pod_status("Case", case_entry),
        ]
        suffix = " (BLE)" if is_ble else ""
        self.batt_lbl.setText(" | ".join(parts) + suffix)

    def closeEvent(self, event) -> None:
        """Release Bluetooth socket and BLE discovery resources when the window closes."""
        self.ble_watcher.stop()
        self.l2cap.close()
        super().closeEvent(event)


def _activate_existing_window(window: AirPodsManager, server: QLocalServer) -> None:
    """Drain pending local-socket pings and bring the existing window to the front."""
    while server.hasPendingConnections():
        conn = server.nextPendingConnection()
        if conn is not None:
            conn.close()
    window.showNormal()
    window.raise_()
    window.activateWindow()


def _single_instance_socket_path() -> str:
    """Return the per-user QLocalServer socket path inside XDG_RUNTIME_DIR."""
    runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    base_name = f"airpods-kde-controller-{os.getuid()}"
    return os.path.join(runtime_dir, base_name) if runtime_dir else base_name


def main() -> int:
    """Start the AirPods Manager GUI, or focus the existing instance if already running."""
    app = QApplication(sys.argv)
    app.setApplicationName("AirPods Manager")
    app.setDesktopFileName(APP_ID)

    # Resource: Local UNIX domain socket used to enforce a single running GUI instance
    server_name = _single_instance_socket_path()
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(SINGLE_INSTANCE_TIMEOUT_MS):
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

    window = AirPodsManager()
    server.newConnection.connect(lambda: _activate_existing_window(window, server))
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
