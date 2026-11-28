"""AirPods KDE Controller — GUI for AirPods noise-control modes and battery status.

Connects to AirPods over Bluetooth L2CAP (Apple Accessory Protocol) for ANC/Transparency/
Adaptive mode switching and live battery updates, falling back to BLE Proximity Pairing
advertisements while disconnected. Enforces a single running instance via QLocalServer.
"""

import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtBluetooth import QBluetoothDeviceDiscoveryAgent, QBluetoothDeviceInfo
from PySide6.QtCore import QSettings, QSocketNotifier, QStandardPaths, QTimer, Signal
from PySide6.QtDBus import QDBusConnection, QDBusMessage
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

APP_ID = "io.github.TincaFlorin.AirPodsManager"
ICON_PATH = Path(__file__).resolve().parent / "airpods.svg"

# Bluetooth / Apple Accessory Protocol (AAP) constants
AAP_PSM = 0x1001
APPLE_MANUFACTURER_ID = 0x004C
BLE_PROXIMITY_PREFIX = b"\x07\x19"
BATTERY_PACKET_HEADER = b"\x04\x00\x04\x00\x04\x00"
MODE_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x0d"
HANDSHAKE_ACK_HEADER = b"\x01\x00\x04\x00"
FEATURES_ACK_HEADER = b"\x04\x00\x04\x00\x2b\x00"

# Listening mode byte values in AAP 0x09 0x00 0x0D packets
MODE_NAMES = {
    1: "Off",
    2: "ANC",
    3: "Transparency",
    4: "Adaptive",
}

# Pod identifiers used in AAP battery packets (0x02 = Right, 0x04 = Left, 0x08 = Case)
POD_RIGHT = 2
POD_LEFT = 4
POD_CASE = 8

# Battery charging/connection states
STATUS_CHARGING = 1
STATUS_DISCHARGING = 2
STATUS_DISCONNECTED = 4

# Timings
SOCKET_TIMEOUT_SEC = 3.0
RETRY_INTERVAL_MS = 3000
BLE_SCAN_TIMEOUT_MS = 5000
BLE_RESTART_DELAY_MS = 2000
SINGLE_INSTANCE_TIMEOUT_MS = 200
HANDSHAKE_FALLBACK_MS = 400

MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
BLUETOOTHCTL_LINE_RE = re.compile(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$")


def _list_paired_devices() -> list[tuple[str, str]]:
    """Return `(mac, name)` pairs for known Bluetooth devices via BlueZ D-Bus (or bluetoothctl)."""
    devices: list[tuple[str, str]] = []
    try:
        bus = QDBusConnection.systemBus()
        if bus.isConnected():
            msg = QDBusMessage.createMethodCall(
                "org.bluez",
                "/",
                "org.freedesktop.DBus.ObjectManager",
                "GetManagedObjects",
            )
            reply = bus.call(msg)
            if reply.type() == QDBusMessage.MessageType.ReplyMessage and reply.arguments():
                managed = reply.arguments()[0]
                if isinstance(managed, dict):
                    for interfaces in managed.values():
                        dev = interfaces.get("org.bluez.Device1") if isinstance(interfaces, dict) else None
                        if isinstance(dev, dict) and "Address" in dev:
                            mac = str(dev["Address"])
                            name = str(dev.get("Name") or dev.get("Alias") or mac).strip()
                            devices.append((mac, name))
                    if devices:
                        return devices
    except Exception:
        pass

    # Fallback for environments where QtDBus cannot reach org.bluez directly
    try:
        out = subprocess.check_output(
            ["bluetoothctl", "devices"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        for line in out.splitlines():
            match = BLUETOOTHCTL_LINE_RE.match(line.strip())
            if match:
                devices.append((match.group(1), match.group(2).strip()))
    except Exception:
        pass
    return devices


def _ble_nibble_to_entry(nibble: int, charging_status: int) -> tuple[int, int]:
    """Convert a 4-bit BLE battery nibble (0-10 in 10% steps, >10 disconnected) to `(level, status)`."""
    if nibble > 10:
        return (255, STATUS_DISCONNECTED)
    return (min(nibble * 10, 100), charging_status)


def _parse_ble_battery(raw: bytes) -> dict[int, tuple[int, int]] | None:
    """Parse Apple Proximity Pairing (0x0719) BLE manufacturer data into pod battery entries."""
    if len(raw) < 27 or not raw.startswith(BLE_PROXIMITY_PREFIX):
        return None

    # Apple Proximity Pairing layout (manufacturer ID 0x004C, prefix 0x07 0x19):
    # - Byte 5 bit 5 (0x20): 0 means left/right nibbles are swapped ("flipped")
    # - Byte 6: upper nibble = one bud's battery (0-10 in 10% steps), lower nibble = other bud
    # - Byte 7: bits 4-5 = bud charging flags, bit 6 (0x40) = case charging, lower nibble = case level
    flipped = (raw[5] & 0x20) == 0
    pod_hi = (raw[6] >> 4) & 0x0F
    pod_lo = raw[6] & 0x0F
    chg_hi = STATUS_CHARGING if (raw[7] & 0x20) else STATUS_DISCHARGING
    chg_lo = STATUS_CHARGING if (raw[7] & 0x10) else STATUS_DISCHARGING

    left_lvl, left_chg = (pod_hi, chg_hi) if flipped else (pod_lo, chg_lo)
    right_lvl, right_chg = (pod_lo, chg_lo) if flipped else (pod_hi, chg_hi)
    case_lvl = raw[7] & 0x0F
    case_chg = STATUS_CHARGING if (raw[7] & 0x40) else STATUS_DISCHARGING

    return {
        POD_LEFT: _ble_nibble_to_entry(left_lvl, left_chg),
        POD_RIGHT: _ble_nibble_to_entry(right_lvl, right_chg),
        POD_CASE: _ble_nibble_to_entry(case_lvl, case_chg),
    }


def _parse_aap_battery(data: bytes) -> dict[int, tuple[int, int]] | None:
    """Parse an L2CAP AAP battery notification packet into pod battery entries."""
    if not data.startswith(BATTERY_PACKET_HEADER) or len(data) < 12:
        return None
    # Starting at byte 7, each pod occupies a 5-byte record: [pod_id, ?, level, status, ?]
    return {data[i]: (data[i + 2], data[i + 3]) for i in range(7, len(data) - 4, 5)}


def _parse_aap_mode(data: bytes) -> str | None:
    """Parse an L2CAP AAP listening-mode notification packet into a mode name."""
    if not data.startswith(MODE_PACKET_HEADER) or len(data) < 8:
        return None
    return MODE_NAMES.get(data[7])


class AirPodsManager(QWidget):
    """Main window for connecting to AirPods, switching listening modes, and showing battery."""

    # Signals bridge the background L2CAP connect thread back onto the Qt UI thread
    connected_signal = Signal(object)
    connect_failed_signal = Signal(str)

    # AAP control packets sent over L2CAP (PSM 0x1001)
    HANDSHAKE = b"\x00\x00\x04\x00\x01\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    SET_FEATURES = b"\x04\x00\x04\x00\x4d\x00\xff\x00\x00\x00\x00\x00\x00\x00"
    NOTIFY_REQ = b"\x04\x00\x04\x00\x0f\x00\xff\xff\xff\xff"  # Subscribe to battery/status updates
    MODES = {
        # "Off": b"\x04\x00\x04\x00\x09\x00\x0d\x01\x00\x00\x00",
        "ANC": b"\x04\x00\x04\x00\x09\x00\x0d\x02\x00\x00\x00",
        "Transparency": b"\x04\x00\x04\x00\x09\x00\x0d\x03\x00\x00\x00",
        "Adaptive": b"\x04\x00\x04\x00\x09\x00\x0d\x04\x00\x00\x00",
    }

    def __init__(self):
        super().__init__()
        icon = QIcon.fromTheme(APP_ID)
        if icon.isNull() and ICON_PATH.exists():
            icon = QIcon(str(ICON_PATH))
        self.setWindowIcon(icon)
        self.setWindowTitle("AirPods KDE Controller")

        self.settings = QSettings("AirPods KDE Controller", "AirPods Manager")
        self.sock: socket.socket | None = None
        self.notifier: QSocketNotifier | None = None
        self._connecting = False
        self._has_battery = False
        self._last_case: tuple[int, int] | None = None
        self._current_mode: str | None = None
        self._features_sent = False
        self._notify_sent = False
        self.default_mac = "04:9D:05:F1:33:3E"  # Fallback MAC if bluetoothctl yields none

        self.retry_timer = QTimer(self)
        self.retry_timer.setInterval(RETRY_INTERVAL_MS)
        self.retry_timer.timeout.connect(self.connect_pods)

        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.timeout.connect(self._ensure_notify_req)

        self.connected_signal.connect(self._on_connected)
        self.connect_failed_signal.connect(self._on_connect_failed)

        self._setup_ble_agent()
        self._build_ui()

        self.refresh_devices()
        self._load_saved_mode()
        QTimer.singleShot(0, self.connect_pods)
        QTimer.singleShot(0, self._start_ble_scan)

    def _setup_ble_agent(self) -> None:
        """Configure the BLE discovery agent used to read battery while L2CAP is disconnected."""
        self.ble_agent = QBluetoothDeviceDiscoveryAgent(self)
        self.ble_agent.setLowEnergyDiscoveryTimeout(BLE_SCAN_TIMEOUT_MS)
        self.ble_agent.deviceDiscovered.connect(self._on_ble_device)
        self.ble_agent.deviceUpdated.connect(self._on_ble_device)
        self.ble_agent.finished.connect(self._on_ble_finished)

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
        for name in self.MODES:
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
        devices = _list_paired_devices()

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
        """Initiate an asynchronous L2CAP connection to the selected AirPods."""
        if force and self.sock is not None:
            self._cleanup_socket()
        if self.sock is not None or self._connecting:
            return
        mac = self._selected_mac()
        if not mac:
            return

        self._connecting = True
        self.retry_timer.stop()
        if force or self.batt_lbl.text() == "Battery: Disconnected":
            self.batt_lbl.setText("Connecting...")
        # Run blocking L2CAP connect() on a daemon thread so the UI stays responsive
        threading.Thread(target=self._connect_worker, args=(mac,), daemon=True).start()

    def _connect_worker(self, mac: str) -> None:
        """Open the blocking L2CAP socket off the UI thread, then hand off via signals."""
        sock = None
        try:
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
            sock.settimeout(SOCKET_TIMEOUT_SEC)
            sock.connect((mac, AAP_PSM))
            # Switch to non-blocking before handing off to Qt's QSocketNotifier event loop
            sock.setblocking(False)
            self.connected_signal.emit(sock)
        except Exception as exc:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self.connect_failed_signal.emit(str(exc))

    def _on_connected(self, sock: socket.socket) -> None:
        """Attach QSocketNotifier and start the AAP handshake sequence."""
        self._connecting = False
        self._stop_ble_scan()  # L2CAP gives exact 1% battery, so BLE polling is no longer needed
        self._cleanup_socket()

        self.sock = sock
        self._features_sent = False
        self._notify_sent = False
        # Integrate the raw Bluetooth socket into Qt's event loop without a reader thread
        self.notifier = QSocketNotifier(self.sock.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self.on_data)

        if not self._has_battery:
            self.batt_lbl.setText("Connected — awaiting battery...")
        self._set_active_mode(self._current_mode)
        self.send_pkt(self.HANDSHAKE)
        if self.sock is not None:
            self._handshake_timer.start(HANDSHAKE_FALLBACK_MS)

    def _send_features_and_wait(self) -> None:
        """Send SET_FEATURES once after HANDSHAKE_ACK."""
        if not self._features_sent:
            self._features_sent = True
            self.send_pkt(self.SET_FEATURES)

    def _ensure_notify_req(self) -> None:
        """Send SET_FEATURES (if needed) and NOTIFY_REQ over the active L2CAP socket."""
        if self.sock is None:
            return
        self._handshake_timer.stop()
        if not self._features_sent:
            self._send_features_and_wait()
        if self.sock is not None and not self._notify_sent:
            self._notify_sent = True
            self.send_pkt(self.NOTIFY_REQ)

    def _on_connect_failed(self, err: str) -> None:
        """Show a friendly status when L2CAP cannot reach the AirPods and retry."""
        self._connecting = False
        if "timed out" in err or "Host is down" in err or "Connection refused" in err:
            msg = "Waiting for AirPods (case closed / disconnected)..."
        else:
            msg = f"Waiting for AirPods... ({err})"
        self._schedule_reconnect(msg)

    def _handle_disconnect(self) -> None:
        """Tear down the dead socket and resume BLE scanning + L2CAP retries."""
        self._cleanup_socket()
        self._set_active_mode(self._current_mode)
        self._schedule_reconnect("Disconnected — waiting for AirPods...")

    def _schedule_reconnect(self, status_text: str) -> None:
        if not self._has_battery:
            self.batt_lbl.setText(status_text)
        self._start_ble_scan()
        self.retry_timer.start()

    def _cleanup_socket(self) -> None:
        """Disable the socket notifier and close the L2CAP socket if open."""
        self._handshake_timer.stop()
        # Disable and schedule deletion of QSocketNotifier before closing the underlying fd
        if self.notifier is not None:
            self.notifier.setEnabled(False)
            self.notifier.deleteLater()
            self.notifier = None
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _start_ble_scan(self) -> None:
        if self.sock is None and not self.ble_agent.isActive():
            self.ble_agent.start(QBluetoothDeviceDiscoveryAgent.DiscoveryMethod.LowEnergyMethod)

    def _stop_ble_scan(self) -> None:
        if self.ble_agent.isActive():
            self.ble_agent.stop()

    def _on_ble_finished(self) -> None:
        """Restart BLE scanning periodically while L2CAP remains disconnected."""
        if self.sock is None:
            QTimer.singleShot(BLE_RESTART_DELAY_MS, self._start_ble_scan)

    def _on_ble_device(self, info: QBluetoothDeviceInfo, *_) -> None:
        """Update battery display from Apple BLE Proximity Pairing advertisements."""
        if self.sock is not None:
            return
        raw = bytes(info.manufacturerData(APPLE_MANUFACTURER_ID))
        pods = _parse_ble_battery(raw)
        if pods is not None:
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
        if mac:
            self.settings.setValue(self._mode_settings_key(mac), mode)
            self.settings.sync()

    def _select_mode(self, mode: str) -> None:
        """Send an ANC/listening-mode packet and update the active mode indicator."""
        self.send_pkt(self.MODES[mode])
        if self.sock is not None:
            self._set_active_mode(mode, persist=True)
        else:
            # Keep button state synced with the last known mode when disconnected
            self._set_active_mode(self._current_mode)

    def _set_active_mode(self, mode: str | None, persist: bool = False) -> None:
        """Highlight the active listening-mode button and update the mode label."""
        self._current_mode = mode
        if mode is None:
            self.mode_lbl.setText("Mode: —")
        elif self.sock is None:
            self.mode_lbl.setText(f"Mode: {mode} (Last known)")
        else:
            self.mode_lbl.setText(f"Mode: {mode}")
        for name, btn in self.mode_buttons.items():
            btn.setChecked(name == mode)
        if persist and mode is not None:
            self._save_mode(mode)

    def send_pkt(self, raw: bytes) -> None:
        """Send a raw AAP packet over the active L2CAP socket."""
        if self.sock is not None:
            try:
                self.sock.send(raw)
            except OSError:
                self._handle_disconnect()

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

    def on_data(self) -> None:
        """Read incoming AAP packets from the L2CAP socket and dispatch battery updates."""
        if self.sock is None:
            return
        try:
            data = self.sock.recv(1024)
        except BlockingIOError:
            return
        except OSError:
            self._handle_disconnect()
            return
        if not data:
            self._handle_disconnect()
            return

        if data.startswith(HANDSHAKE_ACK_HEADER):
            self._send_features_and_wait()
            return
        if data.startswith(FEATURES_ACK_HEADER):
            self._ensure_notify_req()
            return

        pods = _parse_aap_battery(data)
        if pods is not None:
            self._update_battery(pods, is_ble=False)

        mode = _parse_aap_mode(data)
        if mode is not None:
            self._set_active_mode(mode, persist=True)


def _activate_existing_window(window: AirPodsManager, server: QLocalServer) -> None:
    """Drain pending local-socket pings and bring the existing window to the front."""
    while server.hasPendingConnections():
        conn = server.nextPendingConnection()
        if conn is not None:
            conn.close()
    window.showNormal()
    window.raise_()
    window.activateWindow()


def main() -> int:
    """Start the AirPods Manager GUI, or focus the existing instance if already running."""
    app = QApplication(sys.argv)
    app.setApplicationName("AirPods Manager")
    app.setDesktopFileName(APP_ID)

    # Use XDG_RUNTIME_DIR when available so single-instance IPC works both natively and in Flatpak
    runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    base_name = f"airpods-kde-controller-{os.getuid()}"
    server_name = os.path.join(runtime_dir, base_name) if runtime_dir else base_name

    # Probe for an already-running instance; connecting triggers it to raise its window
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(SINGLE_INSTANCE_TIMEOUT_MS):
        probe.disconnectFromServer()
        return 0

    # Remove any stale socket left behind by an unclean exit before listening
    QLocalServer.removeServer(server_name)
    server = QLocalServer(app)
    if not server.listen(server_name):
        return 0

    window = AirPodsManager()
    server.newConnection.connect(lambda: _activate_existing_window(window, server))
    app.aboutToQuit.connect(server.close)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
