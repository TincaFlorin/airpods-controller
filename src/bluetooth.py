"""Bluetooth device discovery, L2CAP AAP transport, and BLE battery scanning.

System resources managed by this module:
- BlueZ system D-Bus service (`org.bluez`) for enumerating paired/known devices, with a
  `bluetoothctl` subprocess fallback when D-Bus is unavailable.
- Linux Bluetooth Classic L2CAP socket (`AF_BLUETOOTH`, `SOCK_SEQPACKET`, PSM `0x1001`)
  connected on a background daemon thread and integrated into Qt's event loop via
  `QSocketNotifier` (always disabled and scheduled for deletion before closing the fd).
- `QBluetoothDeviceDiscoveryAgent` (`LowEnergyMethod`) for passive BLE battery fallback
  while L2CAP is disconnected.
"""

import logging
import re
import socket
import subprocess
import threading
import xml.etree.ElementTree as ET

log = logging.getLogger("airpods.bluetooth")

from PySide6.QtBluetooth import QBluetoothDeviceDiscoveryAgent, QBluetoothDeviceInfo
from PySide6.QtCore import QObject, QSocketNotifier, QTimer, Signal
from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage, QDBusVariant

from protocol import (
    AAP_PSM,
    APPLE_MANUFACTURER_ID,
    FEATURES_ACK_HEADER,
    HANDSHAKE_ACK_HEADER,
    HANDSHAKE_PACKET,
    NOTIFY_REQ_PACKET,
    SET_FEATURES_PACKET,
    parse_aap_battery,
    parse_aap_conversation_awareness,
    parse_aap_ear_detection,
    parse_aap_mode,
    parse_apple_modalias,
    parse_ble_battery,
    parse_ble_model_id,
)

# Timings for socket connection, reconnect polling, and BLE scan cycling
SOCKET_TIMEOUT_SEC = 3.0
RETRY_INTERVAL_MS = 3000
HANDSHAKE_FALLBACK_MS = 400
BLE_SCAN_TIMEOUT_MS = 5000
BLE_RESTART_DELAY_MS = 2000
# Ignore distant BLE Proximity Pairing advertisements to reduce accidental spoofing from nearby devices
BLE_MIN_RSSI = -75
# Bound frames drained per QSocketNotifier wakeup so rapid packet bursts cannot starve the UI loop
MAX_PACKETS_PER_READ = 64

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")
BLUETOOTHCTL_LINE_RE = re.compile(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$")


def _introspect_bluez_nodes(bus: QDBusConnection, path: str) -> list[str]:
    """Return child D-Bus node names under `path` on `org.bluez`."""
    iface = QDBusInterface("org.bluez", path, "org.freedesktop.DBus.Introspectable", bus)
    reply = iface.call("Introspect")
    if reply.type() != QDBusMessage.MessageType.ReplyMessage or not reply.arguments():
        return []
    try:
        root = ET.fromstring(str(reply.arguments()[0]))
    except ET.ParseError:
        return []
    return [node.attrib["name"] for node in root.findall("node") if "name" in node.attrib]


def _get_bluez_device_prop(bus: QDBusConnection, path: str, prop: str):
    """Read a single `org.bluez.Device1` property, unwrapping `QDBusVariant` if present."""
    iface = QDBusInterface("org.bluez", path, "org.freedesktop.DBus.Properties", bus)
    reply = iface.call("Get", "org.bluez.Device1", prop)
    if reply.type() == QDBusMessage.MessageType.ReplyMessage and reply.arguments():
        val = reply.arguments()[0]
        if isinstance(val, QDBusVariant):
            val = val.variant()
        return val
    return None


def _fetch_bluez_devices_via_introspection(bus: QDBusConnection) -> list[dict]:
    """Enumerate `org.bluez.Device1` properties via `Introspect` + `Properties.Get`.

    Used when `GetManagedObjects` returns an opaque `QDBusArgument` in PySide6 6.12+.
    """
    result: list[dict] = []
    for adapter in _introspect_bluez_nodes(bus, "/org/bluez"):
        adapter_path = f"/org/bluez/{adapter}"
        for node in _introspect_bluez_nodes(bus, adapter_path):
            if not node.startswith("dev_"):
                continue
            dev_path = f"{adapter_path}/{node}"
            address = _get_bluez_device_prop(bus, dev_path, "Address")
            if not address:
                continue
            paired = _get_bluez_device_prop(bus, dev_path, "Paired")
            if paired is False:
                continue
            dev: dict[str, object] = {"Address": str(address)}
            for prop in ("Name", "Alias", "Modalias"):
                val = _get_bluez_device_prop(bus, dev_path, prop)
                if val is not None:
                    dev[prop] = str(val)
            result.append(dev)
    return result


def _fetch_bluez_devices() -> list[dict]:
    """Return raw `org.bluez.Device1` property dicts from BlueZ D-Bus, or an empty list."""
    result: list[dict] = []
    # Resource: System D-Bus connection to BlueZ ObjectManager (read-only query, no persistent handle)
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
                        if isinstance(dev, dict) and "Address" in dev and dev.get("Paired") is not False:
                            result.append(dev)
                    log.debug("BlueZ GetManagedObjects returned %d devices", len(result))
                    return result
                log.debug("BlueZ GetManagedObjects returned %s; falling back to introspection", type(managed).__name__)
            else:
                log.debug("BlueZ GetManagedObjects failed: %s", reply.errorMessage())
            result = _fetch_bluez_devices_via_introspection(bus)
            log.debug("BlueZ introspection returned %d paired devices", len(result))
            return result
        log.debug("System D-Bus is not connected")
    except Exception as exc:
        log.debug("BlueZ D-Bus discovery failed: %s", exc)
    return result


def list_paired_devices() -> list[tuple[str, str]]:
    """Return `(mac, name)` pairs for known Bluetooth devices via BlueZ D-Bus (or bluetoothctl)."""
    devices: list[tuple[str, str]] = []
    for dev in _fetch_bluez_devices():
        mac = str(dev["Address"])
        name = str(dev.get("Name") or dev.get("Alias") or mac).strip()
        devices.append((mac, name))
    if devices:
        return devices

    # Fallback subprocess resource for environments where QtDBus cannot reach org.bluez directly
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
        log.debug("bluetoothctl fallback returned %d devices", len(devices))
    except Exception as exc:
        log.debug("bluetoothctl devices fallback failed: %s", exc)
    return devices


def get_device_product_id(mac: str) -> int | None:
    """Look up the Apple Bluetooth Product ID for `mac` from BlueZ `Modalias` (or `bluetoothctl info`)."""
    if not mac or not MAC_RE.fullmatch(mac.strip()):
        return None
    mac = mac.strip()
    target = mac.upper()
    for dev in _fetch_bluez_devices():
        if str(dev.get("Address", "")).upper() == target:
            pid = parse_apple_modalias(str(dev.get("Modalias") or ""))
            if pid is not None:
                log.debug("Resolved Product ID 0x%04X for %s via BlueZ Modalias", pid, target)
                return pid

    try:
        out = subprocess.check_output(
            ["bluetoothctl", "info", mac],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("Modalias:"):
                pid = parse_apple_modalias(stripped)
                if pid is not None:
                    log.debug("Resolved Product ID 0x%04X for %s via bluetoothctl info", pid, target)
                    return pid
    except Exception as exc:
        log.debug("bluetoothctl info fallback failed for %s: %s", target, exc)
    log.debug("No Apple Product ID found for %s", target)
    return None


class L2CAPClient(QObject):
    """Manages the L2CAP socket, AAP handshake sequence, and automatic reconnect retries."""

    connected = Signal()
    disconnected = Signal()
    status_changed = Signal(str)
    battery_received = Signal(object)
    mode_received = Signal(str)
    ear_detection_received = Signal(object)
    conversation_awareness_received = Signal(bool)

    # Internal signals bridge the background connect thread back onto the Qt UI thread
    _socket_ready = Signal(int, object)
    _connect_failed = Signal(int, str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        # Resource: Non-blocking Bluetooth L2CAP socket fd + Qt read notifier (owned by UI thread)
        self.sock: socket.socket | None = None
        self.notifier: QSocketNotifier | None = None
        self._target_mac = ""
        self._connecting = False
        self._closed = False
        self._connect_seq = 0
        self._features_sent = False
        self._notify_sent = False

        # Resource: Qt timers parented to self for automatic cleanup on destruction
        self._retry_timer = QTimer(self)
        self._retry_timer.setInterval(RETRY_INTERVAL_MS)
        self._retry_timer.timeout.connect(self._retry_connect)

        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.timeout.connect(self._ensure_notify_req)

        self._socket_ready.connect(self._on_connected)
        self._connect_failed.connect(self._on_connect_failed)

    def is_connected(self) -> bool:
        """Return True when an active L2CAP socket is open."""
        return self.sock is not None

    @property
    def target_mac(self) -> str:
        """Return the last MAC address targeted by `connect_to()`."""
        return self._target_mac

    def connect_to(self, mac: str, force: bool = False) -> None:
        """Initiate an asynchronous L2CAP connection to `mac`."""
        if self._closed:
            return
        self._target_mac = mac
        if force:
            # Invalidate any in-flight connect worker from a previous target/attempt
            self._connect_seq += 1
            self._connecting = False
            if self.sock is not None:
                self.cleanup_socket()
        if self.sock is not None or self._connecting or not mac:
            return

        self._connecting = True
        self._retry_timer.stop()
        self._connect_seq += 1
        seq = self._connect_seq
        log.debug("L2CAP connecting to %s (seq=%d, force=%s)", mac, seq, force)
        # Run blocking L2CAP connect() on a daemon thread so the Qt UI thread never stalls
        threading.Thread(target=self._connect_worker, args=(mac, seq), daemon=True).start()

    def _retry_connect(self) -> None:
        if self._target_mac:
            self.connect_to(self._target_mac)

    def _connect_worker(self, mac: str, seq: int) -> None:
        """Open the blocking L2CAP socket off the UI thread, then hand off via signals."""
        sock = None
        try:
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
            sock.settimeout(SOCKET_TIMEOUT_SEC)
            sock.connect((mac, AAP_PSM))
            # Switch to non-blocking before handing off to Qt's QSocketNotifier event loop
            sock.setblocking(False)
            if self._closed or seq != self._connect_seq:
                try:
                    sock.close()
                except OSError:
                    pass
                return
            self._socket_ready.emit(seq, sock)
        except Exception as exc:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self._connect_failed.emit(seq, str(exc))

    def _on_connected(self, seq: int, sock: socket.socket) -> None:
        """Attach QSocketNotifier and start the staged AAP handshake."""
        if self._closed or seq != self._connect_seq:
            try:
                sock.close()
            except OSError:
                pass
            return

        self._connecting = False
        self.cleanup_socket()

        self.sock = sock
        self._features_sent = False
        self._notify_sent = False
        # Integrate the raw Bluetooth socket into Qt's event loop without a dedicated reader thread
        self.notifier = QSocketNotifier(self.sock.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self._on_data)

        self.connected.emit()
        self.status_changed.emit("Connected — awaiting battery...")
        self.send_packet(HANDSHAKE_PACKET)
        if self.sock is not None:
            self._handshake_timer.start(HANDSHAKE_FALLBACK_MS)

    def _send_features(self) -> None:
        """Send SET_FEATURES once after HANDSHAKE_ACK."""
        if not self._features_sent:
            self._features_sent = True
            self.send_packet(SET_FEATURES_PACKET)

    def _ensure_notify_req(self) -> None:
        """Send SET_FEATURES (if needed) and NOTIFY_REQ over the active L2CAP socket."""
        if self.sock is None:
            return
        self._handshake_timer.stop()
        if not self._features_sent:
            self._send_features()
        if self.sock is not None and not self._notify_sent:
            self._notify_sent = True
            self.send_packet(NOTIFY_REQ_PACKET)

    def _on_connect_failed(self, seq: int, err: str) -> None:
        """Report friendly connection status and schedule a retry."""
        if self._closed or seq != self._connect_seq:
            return
        self._connecting = False
        log.debug("L2CAP connect failed (seq=%d, target=%s): %s", seq, self._target_mac, err)
        if "timed out" in err or "Host is down" in err or "Connection refused" in err:
            msg = "Waiting for AirPods (case closed / disconnected)..."
        else:
            msg = f"Waiting for AirPods... ({err})"
        self.status_changed.emit(msg)
        self._retry_timer.start()

    def _handle_disconnect(self) -> None:
        """Tear down the dead socket, notify listeners, and schedule reconnect retries."""
        log.debug("L2CAP disconnected (target=%s)", self._target_mac)
        self.cleanup_socket()
        self.disconnected.emit()
        self.status_changed.emit("Disconnected — waiting for AirPods...")
        self._retry_timer.start()

    def cleanup_socket(self) -> None:
        """Stop handshake timer, disable QSocketNotifier, and close the L2CAP socket fd."""
        self._handshake_timer.stop()
        # Disable and schedule deletion of QSocketNotifier *before* closing the underlying fd
        # so Qt's epoll/select loop never polls a closed file descriptor.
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

    def stop_retries(self) -> None:
        """Stop reconnect retries and invalidate any in-flight connection attempt."""
        self._connect_seq += 1
        self._connecting = False
        self._retry_timer.stop()
        self.cleanup_socket()

    def close(self) -> None:
        """Release all timers and socket resources on application shutdown."""
        self._closed = True
        self.stop_retries()

    def send_packet(self, raw: bytes) -> bool:
        """Send a raw AAP packet over the active L2CAP socket."""
        if self.sock is None:
            return False
        try:
            self.sock.send(raw)
            if log.isEnabledFor(logging.DEBUG):
                log.debug("L2CAP TX (%d bytes): %s", len(raw), raw.hex(" "))
            return True
        except BlockingIOError:
            log.debug("L2CAP TX would block (%d bytes)", len(raw))
            return False
        except OSError as exc:
            log.debug("L2CAP TX error: %s", exc)
            self._handle_disconnect()
            return False

    def _on_data(self) -> None:
        """Read incoming AAP packets from the L2CAP socket and emit parsed events."""
        for _ in range(MAX_PACKETS_PER_READ):
            if self.sock is None:
                return
            try:
                data = self.sock.recv(1024)
            except BlockingIOError:
                return
            except OSError as exc:
                log.debug("L2CAP RX error: %s", exc)
                self._handle_disconnect()
                return
            if not data:
                log.debug("L2CAP RX EOF")
                self._handle_disconnect()
                return

            if log.isEnabledFor(logging.DEBUG):
                log.debug("L2CAP RX (%d bytes): %s", len(data), data.hex(" "))

            if data.startswith(HANDSHAKE_ACK_HEADER):
                log.debug("AAP handshake ACK received")
                self._send_features()
                continue
            if data.startswith(FEATURES_ACK_HEADER):
                log.debug("AAP features ACK received")
                self._ensure_notify_req()
                continue

            if (pods := parse_aap_battery(data)) is not None:
                log.debug("Parsed AAP battery: %s", pods)
                self.battery_received.emit(pods)
            elif (mode := parse_aap_mode(data)) is not None:
                log.debug("Parsed AAP mode: %s", mode)
                self.mode_received.emit(mode)
            elif (ears := parse_aap_ear_detection(data)) is not None:
                log.debug("Parsed AAP ear detection: %s", ears)
                self.ear_detection_received.emit(ears)
            elif (conv := parse_aap_conversation_awareness(data)) is not None:
                log.debug("Parsed AAP conversation awareness: %s", conv)
                self.conversation_awareness_received.emit(conv)


class BLEBatteryWatcher(QObject):
    """Scans for Apple BLE Proximity Pairing advertisements while L2CAP is disconnected."""

    battery_received = Signal(object)
    model_detected = Signal(int)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._enabled = False
        self.last_model_id: int | None = None
        # Resource: Qt Bluetooth LE discovery agent (stopped when L2CAP connects to save radio/CPU)
        self._agent = QBluetoothDeviceDiscoveryAgent(self)
        self._agent.setLowEnergyDiscoveryTimeout(BLE_SCAN_TIMEOUT_MS)
        self._agent.deviceDiscovered.connect(self._on_device)
        self._agent.deviceUpdated.connect(self._on_device)
        self._agent.finished.connect(self._on_finished)
        self._agent.errorOccurred.connect(self._on_error)

        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.timeout.connect(self._start_scan)

    def start(self) -> None:
        """Enable periodic BLE scanning for battery advertisements."""
        self._enabled = True
        log.debug("BLE watcher started")
        self._start_scan()

    def stop(self) -> None:
        """Disable BLE scanning and stop any active discovery."""
        if self._enabled:
            log.debug("BLE watcher stopped")
        self._enabled = False
        self._restart_timer.stop()
        if self._agent.isActive():
            self._agent.stop()

    def _start_scan(self) -> None:
        if self._enabled and not self._agent.isActive():
            log.debug("Starting BLE LowEnergy scan (timeout=%dms)", BLE_SCAN_TIMEOUT_MS)
            self._agent.start(QBluetoothDeviceDiscoveryAgent.DiscoveryMethod.LowEnergyMethod)

    def _on_finished(self) -> None:
        if self._enabled:
            self._restart_timer.start(BLE_RESTART_DELAY_MS)

    def _on_error(self, error) -> None:
        log.debug("BLE discovery error (%s): %s", error, self._agent.errorString())
        if (
            self._enabled
            and error
            not in (
                QBluetoothDeviceDiscoveryAgent.Error.UnsupportedPlatformError,
                QBluetoothDeviceDiscoveryAgent.Error.UnsupportedDiscoveryMethod,
            )
            and not self._restart_timer.isActive()
        ):
            self._restart_timer.start(BLE_RESTART_DELAY_MS)

    def _on_device(self, info: QBluetoothDeviceInfo, *_) -> None:
        rssi = info.rssi()
        if rssi == 0 or rssi < BLE_MIN_RSSI:
            raw = bytes(info.manufacturerData(APPLE_MANUFACTURER_ID))
            if raw and log.isEnabledFor(logging.DEBUG):
                log.debug("Ignoring Apple BLE frame with RSSI=%d (min=%d)", rssi, BLE_MIN_RSSI)
            return
        raw = bytes(info.manufacturerData(APPLE_MANUFACTURER_ID))
        pods = parse_ble_battery(raw)
        if pods is not None:
            model_id = parse_ble_model_id(raw)
            self.last_model_id = model_id
            if log.isEnabledFor(logging.DEBUG):
                log.debug(
                    "Parsed BLE frame (rssi=%d, model=%s, pods=%s): %s",
                    rssi,
                    f"0x{model_id:04X}" if model_id is not None else "unknown",
                    pods,
                    raw.hex(" "),
                )
            if model_id is not None:
                self.model_detected.emit(model_id)
            self.battery_received.emit(pods)
        elif raw and log.isEnabledFor(logging.DEBUG):
            log.debug("Unmatched Apple BLE frame (rssi=%d, len=%d): %s", rssi, len(raw), raw.hex(" "))
