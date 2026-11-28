import os, re, sys, socket, subprocess, threading
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox
from PySide6.QtCore import QSocketNotifier, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtBluetooth import QBluetoothDeviceDiscoveryAgent, QBluetoothDeviceInfo
from PySide6.QtNetwork import QLocalServer, QLocalSocket

# Inside AirPodsManager.__init__():

class AirPodsManager(QWidget):
    connected_signal = Signal(object)
    connect_failed_signal = Signal(str)

    HANDSHAKE = b"\x00\x00\x04\x00\x01\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    NOTIFY_REQ = b"\x04\x00\x04\x00\x0f\x00\xff\xff\xff\xff"
    MODES = {
        #"Off": b"\x04\x00\x04\x00\x09\x00\x0d\x01\x00\x00\x00",
        "ANC": b"\x04\x00\x04\x00\x09\x00\x0d\x02\x00\x00\x00",
        "Transparency": b"\x04\x00\x04\x00\x09\x00\x0d\x03\x00\x00\x00",
        "Adaptive": b"\x04\x00\x04\x00\x09\x00\x0d\x04\x00\x00\x00",
    }

    def __init__(self):
        super().__init__()
        self.setWindowIcon(QIcon("airpods.svg"))
        self.setWindowTitle("AirPods KDE Controller")
        self.sock = None
        self.notifier = None
        self._connecting = False
        self._has_battery = False
        self._last_case: tuple[int, int] | None = None
        self.retry_timer = QTimer(self)
        self.retry_timer.setInterval(3000)
        self.retry_timer.timeout.connect(self.connect_pods)
        self.connected_signal.connect(self._on_connected)
        self.connect_failed_signal.connect(self._on_connect_failed)

        self.ble_agent = QBluetoothDeviceDiscoveryAgent(self)
        self.ble_agent.setLowEnergyDiscoveryTimeout(5000)
        self.ble_agent.deviceDiscovered.connect(self._on_ble_device)
        self.ble_agent.deviceUpdated.connect(self._on_ble_device)
        self.ble_agent.finished.connect(self._on_ble_finished)

        layout = QVBoxLayout(self)

        conn_row = QHBoxLayout()
        self.default_mac = "04:9D:05:F1:33:3E"  # Fallback MAC address
        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(240)
        self.device_combo.activated.connect(lambda _: self.connect_pods(force=True))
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

        mode_row = QHBoxLayout()
        for name in self.MODES:
            btn = QPushButton(name)
            btn.clicked.connect(lambda _, m=name: self.send_pkt(self.MODES[m]))
            mode_row.addWidget(btn)
        layout.addLayout(mode_row)

        self.refresh_devices()
        QTimer.singleShot(0, self.connect_pods)
        QTimer.singleShot(0, self._start_ble_scan)

    def refresh_devices(self):
        """Populate the device dropdown from paired/known Bluetooth devices."""
        prev_mac = self._selected_mac() if self.device_combo.count() else ""
        devices: list[tuple[str, str]] = []
        try:
            out = subprocess.check_output(
                ["bluetoothctl", "devices"], text=True, stderr=subprocess.DEVNULL, timeout=2
            )
            for line in out.splitlines():
                m = re.match(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$", line.strip())
                if m:
                    devices.append((m.group(1), m.group(2).strip()))
        except Exception:
            pass

        self.device_combo.clear()
        for mac, name in devices:
            self.device_combo.addItem(f"{name} ({mac})", mac)

        if not devices:
            self.device_combo.addItem(self.default_mac, self.default_mac)
            return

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
        idx = self.device_combo.currentIndex()
        if idx >= 0 and self.device_combo.currentText() == self.device_combo.itemText(idx):
            data = self.device_combo.itemData(idx)
            if isinstance(data, str) and data:
                return data
        text = self.device_combo.currentText().strip()
        m = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", text)
        return m.group(1) if m else text

    def connect_pods(self, force: bool = False):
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
        threading.Thread(target=self._connect_worker, args=(mac,), daemon=True).start()

    def _connect_worker(self, mac: str):
        sock = None
        try:
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
            sock.settimeout(3.0)
            sock.connect((mac, 0x1001))
            sock.setblocking(False)
            self.connected_signal.emit(sock)
        except Exception as e:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self.connect_failed_signal.emit(str(e))

    def _on_connected(self, sock: socket.socket):
        self._connecting = False
        self._stop_ble_scan()
        self._cleanup_socket()
        self.sock = sock
        self.notifier = QSocketNotifier(self.sock.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self.on_data)
        if not self._has_battery:
            self.batt_lbl.setText("Connected — awaiting battery...")
        self.send_pkt(self.HANDSHAKE)
        self.send_pkt(self.NOTIFY_REQ)

    def _on_connect_failed(self, err: str):
        self._connecting = False
        if not self._has_battery:
            if "timed out" in err or "Host is down" in err or "Connection refused" in err:
                self.batt_lbl.setText("Waiting for AirPods (case closed / disconnected)...")
            else:
                self.batt_lbl.setText(f"Waiting for AirPods... ({err})")
        self._start_ble_scan()
        self.retry_timer.start()

    def _cleanup_socket(self):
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

    def _handle_disconnect(self):
        self._cleanup_socket()
        if not self._has_battery:
            self.batt_lbl.setText("Disconnected — waiting for AirPods...")
        self._start_ble_scan()
        self.retry_timer.start()

    def _start_ble_scan(self):
        if self.sock is None and not self.ble_agent.isActive():
            self.ble_agent.start(QBluetoothDeviceDiscoveryAgent.DiscoveryMethod.LowEnergyMethod)

    def _stop_ble_scan(self):
        if self.ble_agent.isActive():
            self.ble_agent.stop()

    def _on_ble_finished(self):
        if self.sock is None:
            QTimer.singleShot(2000, self._start_ble_scan)

    def _on_ble_device(self, info: QBluetoothDeviceInfo, *_):
        if self.sock is not None:
            return
        raw = bytes(info.manufacturerData(0x004C))
        if len(raw) < 27 or not raw.startswith(b"\x07\x19"):
            return
        flipped = (raw[5] & 0x20) == 0
        pod_hi = (raw[6] >> 4) & 0x0F
        pod_lo = raw[6] & 0x0F
        chg_hi = 1 if (raw[7] & 0x20) else 2
        chg_lo = 1 if (raw[7] & 0x10) else 2
        left_lvl, left_chg = (pod_lo, chg_lo) if not flipped else (pod_hi, chg_hi)
        right_lvl, right_chg = (pod_hi, chg_hi) if not flipped else (pod_lo, chg_lo)
        case_lvl = raw[7] & 0x0F
        case_chg = 1 if (raw[7] & 0x40) else 2

        def _ble_entry(nibble: int, chg: int) -> tuple[int, int]:
            if nibble > 10:
                return (255, 4)
            return (min(nibble * 10, 100), chg)

        pods = {
            2: _ble_entry(left_lvl, left_chg),
            4: _ble_entry(right_lvl, right_chg),
            8: _ble_entry(case_lvl, case_chg),
        }
        self._update_battery(pods, is_ble=True)

    def send_pkt(self, raw: bytes):
        if self.sock:
            try:
                self.sock.send(raw)
            except OSError:
                self._handle_disconnect()

    @staticmethod
    def _format_pod_status(name: str, entry: tuple[int, int] | None) -> str:
        """Format battery percentage and static charging indicator for a single component."""
        if entry is None:
            return f"{name}: ?%"
        level, status = entry
        if status == 4 or level > 100:
            return f"{name}: {level}% (Disconnected)" if level <= 100 else f"{name}: Disconnected"
        if status == 1:
            return f'{name}: <span style="color: #22c55e;">{level}% ⚡</span>'
        return f"{name}: {level}%"

    def _update_battery(self, pods: dict[int, tuple[int, int]], is_ble: bool = False):
        self._has_battery = True
        case_entry = pods.get(8)
        if case_entry is not None and case_entry[1] != 4 and case_entry[0] <= 100:
            self._last_case = case_entry
        elif self._last_case is not None:
            # The case has no Bluetooth radio of its own; keep its last known level when buds are removed.
            case_entry = (self._last_case[0], 2)

        parts = [
            self._format_pod_status("L", pods.get(2)),
            self._format_pod_status("R", pods.get(4)),
            self._format_pod_status("Case", case_entry),
        ]
        suffix = " (BLE)" if is_ble else ""
        self.batt_lbl.setText(" | ".join(parts) + suffix)

    def on_data(self):
        if not self.sock:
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
        if data.startswith(b"\x04\x00\x04\x00\x04\x00") and len(data) >= 12:
            pods = {data[i]: (data[i + 2], data[i + 3]) for i in range(7, len(data) - 4, 5)}
            self._update_battery(pods, is_ble=False)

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
    app = QApplication(sys.argv)
    server_name = f"airpods-kde-controller-{os.getuid()}"

    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(200):
        probe.disconnectFromServer()
        return 0

    QLocalServer.removeServer(server_name)
    server = QLocalServer(app)
    if not server.listen(server_name):
        return 0

    w = AirPodsManager()
    server.newConnection.connect(lambda: _activate_existing_window(w, server))
    app.aboutToQuit.connect(server.close)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())