'''
 python3 -m venv airpods_venv && source airpods_venv/bin/activate && pip install PySide6 && python3 airpods_manager.py
'''
import sys, socket, threading
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit
from PySide6.QtCore import QSocketNotifier, QTimer, Signal
from PySide6.QtGui import QIcon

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
        self.retry_timer = QTimer(self)
        self.retry_timer.setInterval(3000)
        self.retry_timer.timeout.connect(self.connect_pods)
        self.connected_signal.connect(self._on_connected)
        self.connect_failed_signal.connect(self._on_connect_failed)

        layout = QVBoxLayout(self)

        conn_row = QHBoxLayout()
        mac_address = "04:9D:05:F1:33:3E"  # Replace with your AirPods' MAC address
        self.mac_input = QLineEdit(mac_address)
        btn_conn = QPushButton("Connect")
        btn_conn.clicked.connect(lambda: self.connect_pods(force=True))
        conn_row.addWidget(self.mac_input)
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

        QTimer.singleShot(0, self.connect_pods)

    def connect_pods(self, force: bool = False):
        if force and self.sock is not None:
            self._cleanup_socket()
        if self.sock is not None or self._connecting:
            return
        mac = self.mac_input.text().strip()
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
        self._cleanup_socket()
        self.sock = sock
        self.notifier = QSocketNotifier(self.sock.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self.on_data)
        self.batt_lbl.setText("Connected — awaiting battery...")
        self.send_pkt(self.HANDSHAKE)
        self.send_pkt(self.NOTIFY_REQ)

    def _on_connect_failed(self, err: str):
        self._connecting = False
        self.batt_lbl.setText(f"Waiting for AirPods... ({err})")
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
        self.batt_lbl.setText("Disconnected — waiting for AirPods...")
        self.retry_timer.start()

    def send_pkt(self, raw: bytes):
        if self.sock:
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
        if status == 4 or level > 100:
            return f"{name}: {level}% (Disconnected)" if level <= 100 else f"{name}: Disconnected"
        if status == 1:
            return f'{name}: <span style="color: #22c55e;">{level}%</span> 🔋'
        return f"{name}: {level}%"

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
            parts = [
                self._format_pod_status("L", pods.get(2)),
                self._format_pod_status("R", pods.get(4)),
                self._format_pod_status("Case", pods.get(8)),
            ]
            self.batt_lbl.setText(" | ".join(parts))

app = QApplication(sys.argv)
w = AirPodsManager()
w.show()
sys.exit(app.exec())