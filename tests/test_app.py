"""Offline unit tests for protocol parsing, Bluetooth transport, desktop helpers, and GUI."""

import ast
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from PySide6.QtCore import QEvent, QSettings, QTimer
from PySide6.QtDBus import QDBusMessage, QDBusVariant
from PySide6.QtGui import QCloseEvent, QFont, QFontMetrics
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

import bluetooth
import cli
import desktop
import main
import protocol

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])
_APP.setQuitOnLastWindowClosed(False)


class ProtocolTests(unittest.TestCase):
    def test_airpods_generation_models_and_identifiers(self) -> None:
        self.assertEqual(protocol.parse_apple_modalias("bluetooth:v004Cp2014d06A0"), 0x2014)
        self.assertEqual(protocol.parse_apple_modalias("bluetooth:v004cp201bd0100"), 0x201B)
        self.assertIsNone(protocol.parse_apple_modalias("bluetooth:v046DpB369d0012"))

        ble_pkt = b"\x07\x19\x01\x0e\x20" + b"\x00" * 22
        self.assertEqual(protocol.parse_ble_model_id(ble_pkt), 0x200E)
        self.assertIsNone(protocol.parse_ble_model_id(b"\x07\x19\x01"))

        # Non-ANC generations
        for pid in (0x2002, 0x200F, 0x2013, 0x2019):
            model = protocol.get_airpods_model(pid)
            self.assertEqual(model.supported_modes, ())
            self.assertFalse(model.supports_conversation_awareness)
            self.assertFalse(model.is_single_battery)

        # AirPods Pro 1: Off/ANC/Transparency, no Adaptive or Conversation Awareness
        pro1 = protocol.get_airpods_model(0x200E)
        self.assertEqual(pro1.supported_modes, ("Off", "ANC", "Transparency"))
        self.assertFalse(pro1.supports_conversation_awareness)

        # AirPods Pro 2/3 & AirPods 4 ANC: full mode suite + Conversation Awareness
        for pid in (0x2014, 0x2024, 0x2027, 0x201B):
            model = protocol.get_airpods_model(pid)
            self.assertEqual(model.supported_modes, ("Off", "ANC", "Transparency", "Adaptive"))
            self.assertTrue(model.supports_conversation_awareness)

        # AirPods Max: single battery, no case, Off/ANC/Transparency
        for pid in (0x200A, 0x201F):
            max_model = protocol.get_airpods_model(pid)
            self.assertEqual(max_model.supported_modes, ("Off", "ANC", "Transparency"))
            self.assertFalse(max_model.has_case)
            self.assertTrue(max_model.is_single_battery)
            self.assertFalse(max_model.supports_conversation_awareness)

        # Unknown model defaults to permissive mode support
        self.assertEqual(protocol.get_airpods_model(None), protocol.UNKNOWN_AIRPODS_MODEL)

    def test_ble_nibble_to_entry_boundaries(self) -> None:
        self.assertEqual(
            protocol.ble_nibble_to_entry(0, protocol.STATUS_DISCHARGING),
            (0, protocol.STATUS_DISCHARGING),
        )
        self.assertEqual(
            protocol.ble_nibble_to_entry(10, protocol.STATUS_CHARGING),
            (100, protocol.STATUS_CHARGING),
        )
        self.assertEqual(
            protocol.ble_nibble_to_entry(11, protocol.STATUS_CHARGING),
            (255, protocol.STATUS_DISCONNECTED),
        )

    def test_parse_aap_mode_and_invalid_packets(self) -> None:
        for name, pkt in protocol.MODE_PACKETS.items():
            self.assertEqual(protocol.parse_aap_mode(pkt), name)
        self.assertIsNone(protocol.parse_aap_mode(b"\x04\x00\x04\x00\x09\x00\x0d"))
        self.assertIsNone(protocol.parse_aap_mode(b"\x04\x00\x04\x00\x09\x00\x0d\x99"))
        self.assertIsNone(protocol.parse_aap_mode(b"\x00\x00\x00\x00\x00\x00\x00\x02"))

    def test_parse_aap_battery(self) -> None:
        pkt = (
            b"\x04\x00\x04\x00\x04\x00\x03"
            b"\x04\x00\x50\x02\x00"
            b"\x02\x00\x5a\x01\x00"
            b"\x08\x00\x28\x02\x00"
        )
        self.assertEqual(
            protocol.parse_aap_battery(pkt),
            {
                protocol.POD_LEFT: (80, protocol.STATUS_DISCHARGING),
                protocol.POD_RIGHT: (90, protocol.STATUS_CHARGING),
                protocol.POD_CASE: (40, protocol.STATUS_DISCHARGING),
            },
        )
        self.assertIsNone(protocol.parse_aap_battery(b"\x04\x00\x04\x00\x04\x00\x01"))
        self.assertIsNone(protocol.parse_aap_battery(b"\x04\x00\x04\x00\x04\x00\x00\x04\x00\x50\x02\x00"))
        self.assertIsNone(protocol.parse_aap_battery(b"\x00" * 15))

        # Trailing bytes beyond the declared pod count (byte 6) are ignored
        with_trailing = b"\x04\x00\x04\x00\x04\x00\x01\x04\x00\x50\x02\x00\x02\x00\x5a\x01\x00"
        self.assertEqual(
            protocol.parse_aap_battery(with_trailing),
            {protocol.POD_LEFT: (80, protocol.STATUS_DISCHARGING)},
        )

        # Unknown-only pod IDs are filtered out so UI does not reset valid cards
        unknown_pod = b"\x04\x00\x04\x00\x04\x00\x01\x7f\x00\x50\x02\x00"
        self.assertIsNone(protocol.parse_aap_battery(unknown_pod))

    def test_parse_ble_battery_flipped_unflipped_and_invalid(self) -> None:
        self.assertIsNone(protocol.parse_ble_battery(b"\x07\x19" + b"\x00" * 10))
        self.assertIsNone(protocol.parse_ble_battery(b"\x01\x02" + b"\x00" * 25))

        # Flipped (byte 5 bit 5 == 0): hi nibble -> Left (80%), lo nibble -> Right (90% charging)
        raw_flipped = b"\x07\x19\x00\x00\x00\x00\x89\x55" + b"\x00" * 19
        self.assertEqual(
            protocol.parse_ble_battery(raw_flipped),
            {
                protocol.POD_LEFT: (80, protocol.STATUS_DISCHARGING),
                protocol.POD_RIGHT: (90, protocol.STATUS_CHARGING),
                protocol.POD_CASE: (50, protocol.STATUS_CHARGING),
            },
        )

        # Unflipped (byte 5 bit 5 == 0x20): hi nibble -> Right, lo nibble -> Left
        raw_unflipped = b"\x07\x19\x00\x00\x00\x20\x64\x18" + b"\x00" * 19
        self.assertEqual(
            protocol.parse_ble_battery(raw_unflipped),
            {
                protocol.POD_LEFT: (40, protocol.STATUS_CHARGING),
                protocol.POD_RIGHT: (60, protocol.STATUS_DISCHARGING),
                protocol.POD_CASE: (80, protocol.STATUS_DISCHARGING),
            },
        )

        # Disconnected nibbles (>10)
        raw_disc = b"\x07\x19\x00\x00\x00\x20\xf7\x0f" + b"\x00" * 19
        self.assertEqual(
            protocol.parse_ble_battery(raw_disc),
            {
                protocol.POD_LEFT: (70, protocol.STATUS_DISCHARGING),
                protocol.POD_RIGHT: (255, protocol.STATUS_DISCONNECTED),
                protocol.POD_CASE: (255, protocol.STATUS_DISCONNECTED),
            },
        )

    def test_parse_ear_detection_and_conversation_awareness(self) -> None:
        self.assertEqual(
            protocol.parse_aap_ear_detection(b"\x04\x00\x04\x00\x06\x00\x00\x02"),
            (protocol.EAR_IN_EAR, protocol.EAR_IN_CASE),
        )
        self.assertIsNone(protocol.parse_aap_ear_detection(b"\x04\x00\x04\x00\x06\x00\x00"))
        self.assertIsNone(protocol.parse_aap_ear_detection(b"\x00" * 8))

        self.assertTrue(
            protocol.parse_aap_conversation_awareness(protocol.CONVERSATION_PACKETS[True])
        )
        self.assertFalse(
            protocol.parse_aap_conversation_awareness(protocol.CONVERSATION_PACKETS[False])
        )
        self.assertIsNone(
            protocol.parse_aap_conversation_awareness(b"\x04\x00\x04\x00\x09\x00\x28\x99")
        )
        self.assertIsNone(
            protocol.parse_aap_conversation_awareness(b"\x04\x00\x04\x00\x09\x00\x28")
        )

    def test_configure_debug_logging_and_env(self) -> None:
        buf = io.StringIO()
        try:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(protocol.DEBUG_ENV_VAR, None)
                os.environ.pop("QT_LOGGING_RULES", None)
                self.assertFalse(protocol.configure_debug_logging(False))
                with contextlib.redirect_stderr(buf):
                    self.assertTrue(protocol.configure_debug_logging(True))
                    bluetooth.log.debug("probe packet")
                self.assertIn("probe packet", buf.getvalue())
                self.assertEqual(os.environ.get(protocol.DEBUG_ENV_VAR), "1")
                self.assertIn("qt.bluetooth*=true", os.environ.get("QT_LOGGING_RULES", ""))
        finally:
            os.environ.pop(protocol.DEBUG_ENV_VAR, None)
            os.environ.pop("QT_LOGGING_RULES", None)
            protocol.configure_debug_logging(False)


class BluetoothTests(unittest.TestCase):
    def test_list_paired_devices_and_product_id_lookup(self) -> None:
        reply = MagicMock()
        reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
        reply.arguments.return_value = [
            {
                "/org/bluez/hci0/dev_AA": {
                    "org.bluez.Device1": {
                        "Address": "AA:BB:CC:DD:EE:FF",
                        "Name": "My AirPods",
                        "Modalias": "bluetooth:v004Cp2024d06A0",
                    }
                },
                "/org/bluez/hci0/dev_11": {
                    "org.bluez.Device1": {"Address": "11:22:33:44:55:66", "Alias": "Speaker"}
                },
                "/org/bluez/hci0/dev_22": {
                    "org.bluez.Device1": {
                        "Address": "22:33:44:55:66:77",
                        "Alias": "Unpaired BLE",
                        "Paired": False,
                    }
                },
            }
        ]
        bus = MagicMock()
        bus.isConnected.return_value = True
        bus.call.return_value = reply
        with patch("bluetooth.QDBusConnection.systemBus", return_value=bus):
            self.assertEqual(
                bluetooth.list_paired_devices(),
                [("AA:BB:CC:DD:EE:FF", "My AirPods"), ("11:22:33:44:55:66", "Speaker")],
            )
            self.assertEqual(bluetooth.get_device_product_id("aa:bb:cc:dd:ee:ff"), 0x2024)
            self.assertIsNone(bluetooth.get_device_product_id("11:22:33:44:55:66"))

        bus.isConnected.return_value = False
        with (
            patch("bluetooth.QDBusConnection.systemBus", return_value=bus),
            patch(
                "bluetooth.subprocess.check_output",
                return_value="Device 00:11:22:33:44:55 Fallback Pods\nignored line\n",
            ),
        ):
            self.assertEqual(
                bluetooth.list_paired_devices(),
                [("00:11:22:33:44:55", "Fallback Pods")],
            )

        with (
            patch("bluetooth.QDBusConnection.systemBus", return_value=bus),
            patch(
                "bluetooth.subprocess.check_output",
                return_value="Name: AirPods 4\nModalias: bluetooth:v004Cp201Bd0100\n",
            ),
        ):
            self.assertEqual(bluetooth.get_device_product_id("00:11:22:33:44:55"), 0x201B)

        with (
            patch("bluetooth.QDBusConnection.systemBus", side_effect=RuntimeError("no dbus")),
            patch("bluetooth.subprocess.check_output", side_effect=OSError("no bluetoothctl")),
        ):
            self.assertEqual(bluetooth.list_paired_devices(), [])
            self.assertIsNone(bluetooth.get_device_product_id("00:11:22:33:44:55"))

    def test_bluez_introspection_fallback_handles_opaque_managed_objects(self) -> None:
        from PySide6.QtDBus import QDBusVariant

        reply_opaque = MagicMock()
        reply_opaque.type.return_value = QDBusMessage.MessageType.ReplyMessage
        reply_opaque.arguments.return_value = [object()]

        bus = MagicMock()
        bus.isConnected.return_value = True
        bus.call.return_value = reply_opaque

        xml_by_path = {
            "/org/bluez": '<node><node name="hci0"/></node>',
            "/org/bluez/hci0": (
                '<node>'
                '<node name="dev_AA_BB_CC_DD_EE_FF"/>'
                '<node name="dev_11_22_33_44_55_66"/>'
                '</node>'
            ),
        }
        props_by_path = {
            "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF": {
                "Address": "AA:BB:CC:DD:EE:FF",
                "Paired": True,
                "Name": "AirPods Pro 2",
                "Modalias": "bluetooth:v004Cp2024d06A0",
            },
            "/org/bluez/hci0/dev_11_22_33_44_55_66": {
                "Address": "11:22:33:44:55:66",
                "Paired": False,
                "Name": "Nearby Unpaired BLE",
            },
        }

        def fake_iface(service: str, path: str, iface_name: str, _bus: object) -> MagicMock:
            mock_iface = MagicMock()

            def fake_call(method: str, *args: object) -> MagicMock:
                r = MagicMock()
                if method == "Introspect" and path in xml_by_path:
                    r.type.return_value = QDBusMessage.MessageType.ReplyMessage
                    r.arguments.return_value = [xml_by_path[path]]
                elif method == "Get" and path in props_by_path and len(args) == 2 and args[1] in props_by_path[path]:
                    r.type.return_value = QDBusMessage.MessageType.ReplyMessage
                    r.arguments.return_value = [QDBusVariant(props_by_path[path][str(args[1])])]
                else:
                    r.type.return_value = QDBusMessage.MessageType.ErrorMessage
                    r.arguments.return_value = []
                return r

            mock_iface.call.side_effect = fake_call
            return mock_iface

        with (
            patch("bluetooth.QDBusConnection.systemBus", return_value=bus),
            patch("bluetooth.QDBusInterface", side_effect=fake_iface),
        ):
            self.assertEqual(
                bluetooth.list_paired_devices(),
                [("AA:BB:CC:DD:EE:FF", "AirPods Pro 2")],
            )
            self.assertEqual(bluetooth.get_device_product_id("aa:bb:cc:dd:ee:ff"), 0x2024)

    def test_l2cap_connect_worker_success_and_failure(self) -> None:
        client = bluetooth.L2CAPClient()
        client._socket_ready.disconnect(client._on_connected)
        ready_events: list[tuple[int, object]] = []
        failed_events: list[tuple[int, str]] = []
        client._socket_ready.connect(lambda seq, s: ready_events.append((seq, s)))
        client._connect_failed.connect(lambda seq, err: failed_events.append((seq, err)))

        mock_sock = MagicMock()
        client._connect_seq = 7
        with (
            patch("bluetooth.socket.AF_BLUETOOTH", 31, create=True),
            patch("bluetooth.socket.BTPROTO_L2CAP", 0, create=True),
            patch("bluetooth.socket.socket", return_value=mock_sock),
        ):
            client._connect_worker("AA:BB:CC:DD:EE:FF", 7)
        mock_sock.settimeout.assert_called_once_with(bluetooth.SOCKET_TIMEOUT_SEC)
        mock_sock.connect.assert_called_once_with(("AA:BB:CC:DD:EE:FF", protocol.AAP_PSM))
        mock_sock.setblocking.assert_called_once_with(False)
        self.assertEqual(ready_events, [(7, mock_sock)])

        failing_sock = MagicMock()
        failing_sock.connect.side_effect = OSError("Host is down")
        with (
            patch("bluetooth.socket.AF_BLUETOOTH", 31, create=True),
            patch("bluetooth.socket.BTPROTO_L2CAP", 0, create=True),
            patch("bluetooth.socket.socket", return_value=failing_sock),
        ):
            client._connect_worker("AA:BB:CC:DD:EE:FF", 8)
        failing_sock.close.assert_called_once()
        self.assertEqual(failed_events, [(8, "Host is down")])

        # Socket connected after close() / superseded seq is closed immediately without emitting
        stale_sock = MagicMock()
        ready_events.clear()
        with (
            patch("bluetooth.socket.AF_BLUETOOTH", 31, create=True),
            patch("bluetooth.socket.BTPROTO_L2CAP", 0, create=True),
            patch("bluetooth.socket.socket", return_value=stale_sock),
        ):
            client._connect_seq = 9
            client._connect_worker("AA:BB:CC:DD:EE:FF", 8)
        stale_sock.close.assert_called_once()
        self.assertEqual(ready_events, [])
        client.close()

    def test_l2cap_fallback_force_reconnect_and_errors(self) -> None:
        client = bluetooth.L2CAPClient()
        statuses: list[str] = []
        disconnected: list[bool] = []
        client.status_changed.connect(statuses.append)
        client.disconnected.connect(lambda: disconnected.append(True))

        self.assertFalse(client.send_packet(b"abc"))

        # Stale connect_failed is ignored
        client._connect_seq = 5
        client._on_connect_failed(4, "timed out")
        self.assertEqual(statuses, [])

        # Current connect_failed reports friendly status and generic status
        client._on_connect_failed(5, "timed out")
        self.assertEqual(statuses[-1], "Waiting for AirPods (case closed / disconnected)...")
        client._on_connect_failed(5, "Permission denied")
        self.assertEqual(statuses[-1], "Waiting for AirPods... (Permission denied)")
        client._retry_timer.stop()

        # Fallback _ensure_notify_req sends SET_FEATURES + NOTIFY_REQ if no ACKs arrived
        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        client._on_connected(client._connect_seq, s_app)
        self.assertEqual(s_dev.recv(1024), protocol.HANDSHAKE_PACKET)
        client._ensure_notify_req()
        self.assertEqual(s_dev.recv(1024), protocol.SET_FEATURES_PACKET)
        self.assertEqual(s_dev.recv(1024), protocol.NOTIFY_REQ_PACKET)

        # Multi-packet drain reads queued handshake ACK + mode notification in one _on_data call
        modes_seen: list[str] = []
        client.mode_received.connect(modes_seen.append)
        client._features_sent = False
        s_dev.send(protocol.HANDSHAKE_ACK_HEADER + b"\x00")
        s_dev.send(protocol.MODE_PACKETS["ANC"])
        client._on_data()
        self.assertEqual(modes_seen, ["ANC"])
        self.assertEqual(s_dev.recv(1024), protocol.SET_FEATURES_PACKET)
        client._handshake_timer.stop()

        # BlockingIOError on empty non-blocking recv does not disconnect
        client._on_data()
        self.assertTrue(client.is_connected())

        # Peer EOF triggers _handle_disconnect
        s_dev.close()
        client._on_data()
        self.assertFalse(client.is_connected())
        self.assertEqual(len(disconnected), 1)

        # send_packet BlockingIOError returns False without disconnecting; other OSError disconnects
        fake_sock = MagicMock()
        fake_sock.fileno.return_value = 0
        fake_sock.send.side_effect = BlockingIOError("would block")
        client.sock = fake_sock
        self.assertFalse(client.send_packet(b"\x01"))
        self.assertTrue(client.is_connected())

        fake_sock.send.side_effect = OSError("broken pipe")
        self.assertFalse(client.send_packet(b"\x01"))
        self.assertFalse(client.is_connected())

        # _on_data caps reads per wakeup to MAX_PACKETS_PER_READ so floods cannot starve Qt
        flood_sock = MagicMock()
        flood_sock.recv.return_value = protocol.MODE_PACKETS["Off"]
        client.sock = flood_sock
        client._on_data()
        self.assertEqual(flood_sock.recv.call_count, bluetooth.MAX_PACKETS_PER_READ)
        client.sock = None

        # Invalid MAC inputs are rejected before calling `bluetoothctl info`
        with patch("bluetooth.subprocess.check_output") as mock_bt:
            self.assertIsNone(bluetooth.get_device_product_id("--help"))
            self.assertIsNone(bluetooth.get_device_product_id("not-a-mac"))
            mock_bt.assert_not_called()

        # connect_to(force=True) increments seq and spawns worker, ignored after close()
        with patch("bluetooth.threading.Thread") as mock_thread:
            client.connect_to("AA:BB:CC:DD:EE:FF", force=True)
            mock_thread.assert_called_once()
            client.close()
            mock_thread.reset_mock()
            client.connect_to("AA:BB:CC:DD:EE:FF", force=True)
            mock_thread.assert_not_called()

    def test_ble_watcher_lifecycle(self) -> None:
        watcher = bluetooth.BLEBatteryWatcher()
        with patch.object(watcher._agent, "start") as mock_start, patch.object(
            watcher._agent, "stop"
        ) as mock_stop:
            watcher._agent.isActive = MagicMock(return_value=False)
            watcher.start()
            mock_start.assert_called_once()
            watcher._on_finished()
            self.assertTrue(watcher._restart_timer.isActive())
            watcher._agent.isActive = MagicMock(return_value=True)
            watcher.stop()
            self.assertFalse(watcher._restart_timer.isActive())
            mock_stop.assert_called_once()

            # Transient BLE errors schedule a restart while enabled, except unsupported platform/method
            from PySide6.QtBluetooth import QBluetoothDeviceDiscoveryAgent

            watcher._enabled = True
            watcher._on_error(QBluetoothDeviceDiscoveryAgent.Error.PoweredOffError)
            self.assertTrue(watcher._restart_timer.isActive())
            watcher._restart_timer.stop()
            watcher._on_error(QBluetoothDeviceDiscoveryAgent.Error.UnsupportedPlatformError)
            self.assertFalse(watcher._restart_timer.isActive())
            watcher._enabled = False


class DesktopTests(unittest.TestCase):
    def test_autostart_path_and_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.environ.get("XDG_CONFIG_HOME")
            try:
                os.environ["XDG_CONFIG_HOME"] = tmp
                self.assertEqual(
                    desktop.autostart_desktop_path(),
                    Path(tmp) / "autostart" / "airpods-controller.desktop",
                )
            finally:
                if prev is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = prev

            entry_path = Path(tmp) / "autostart" / "airpods-controller.desktop"
            self.assertFalse(desktop.is_autostart_enabled(entry_path))
            desktop.set_autostart_enabled(
                True,
                "/usr/bin/python3",
                Path("/opt/airpods/main.py"),
                Path("/opt/airpods/airpods.svg"),
                entry_path,
            )
            self.assertTrue(desktop.is_autostart_enabled(entry_path))
            content = entry_path.read_text(encoding="utf-8")
            self.assertIn('Exec="/usr/bin/python3" "/opt/airpods/main.py" --tray', content)
            desktop.set_autostart_enabled(
                False,
                "/usr/bin/python3",
                Path("/opt/airpods/main.py"),
                Path("/opt/airpods/airpods.svg"),
                entry_path,
            )
            self.assertFalse(desktop.is_autostart_enabled(entry_path))

    def test_flatpak_autostart_uses_background_portal(self) -> None:
        bus = MagicMock()
        bus.isConnected.return_value = True
        reply_ok = MagicMock()
        reply_ok.type.return_value = QDBusMessage.MessageType.ReplyMessage
        iface = MagicMock()
        iface.call.return_value = reply_ok

        with (
            patch("desktop.is_flatpak", return_value=True),
            patch("desktop.QDBusConnection.sessionBus", return_value=bus),
            patch("desktop.QDBusInterface", return_value=iface) as mock_iface_cls,
        ):
            ok = desktop.set_autostart_enabled(
                True,
                "/usr/bin/python3",
                Path("/app/lib/airpods-controller/main.py"),
                Path("/app/share/icons/app.svg"),
            )
        self.assertTrue(ok)
        mock_iface_cls.assert_called_once_with(
            desktop.PORTAL_DEST, desktop.PORTAL_PATH, desktop.PORTAL_BACKGROUND_IFACE, bus
        )
        method, parent_win, opts = iface.call.call_args[0]
        self.assertEqual(method, "RequestBackground")
        self.assertEqual(parent_win, "")
        self.assertTrue(opts["autostart"])
        self.assertEqual(opts["commandline"], ["airpods-controller", "--tray"])

        bus.isConnected.return_value = False
        self.assertFalse(desktop.set_flatpak_autostart_enabled(False, bus=bus))

    def test_autostart_escapes_percent_and_rejects_newlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            entry_path = Path(tmp) / "autostart.desktop"
            desktop.set_autostart_enabled(
                True,
                "/usr/bin/python3",
                Path("/opt/100%dir/main.py"),
                Path("/opt/100%dir/airpods.svg"),
                entry_path,
            )
            content = entry_path.read_text(encoding="utf-8")
            self.assertIn('Exec="/usr/bin/python3" "/opt/100%%dir/main.py" --tray', content)
            with self.assertRaises(ValueError):
                desktop.set_autostart_enabled(
                    True,
                    "/usr/bin/python3",
                    Path("/tmp/bad\nExec=evil/main.py"),
                    Path("/tmp/airpods.svg"),
                    entry_path,
                )
            with self.assertRaises(ValueError):
                desktop._sanitize_desktop_value("/tmp/bad\x00path")

    def test_send_desktop_notification(self) -> None:
        import threading

        reaped = threading.Event()
        with patch("desktop.subprocess.Popen") as mock_popen:
            mock_popen.return_value.wait.side_effect = reaped.set
            self.assertTrue(desktop.send_desktop_notification("--leading-dash", "Body"))
            mock_popen.assert_called_once()
            cmd = mock_popen.call_args[0][0]
            self.assertEqual(cmd[-3:], ["--", "--leading-dash", "Body"])
            self.assertTrue(reaped.wait(timeout=1.0))
        with patch("desktop.subprocess.Popen", side_effect=OSError("missing notify-send")):
            self.assertFalse(desktop.send_desktop_notification("Title", "Body"))

    def test_mpris_list_services_status_and_pause_resume(self) -> None:
        ctrl = desktop.MPRISController()
        bus = MagicMock()
        bus.isConnected.return_value = True

        list_reply = MagicMock()
        list_reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
        list_reply.arguments.return_value = [
            ["org.freedesktop.DBus", "org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.vlc"]
        ]
        bus.call.return_value = list_reply
        self.assertEqual(
            ctrl._list_mpris_services(bus),
            ["org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.vlc"],
        )

        # Unwraps QDBusVariant and handles ErrorMessage
        ok_reply = MagicMock()
        ok_reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
        ok_reply.arguments.return_value = [QDBusVariant("Playing")]
        err_reply = MagicMock()
        err_reply.type.return_value = QDBusMessage.MessageType.ErrorMessage
        iface = MagicMock()
        iface.call.side_effect = [ok_reply, err_reply]
        with patch("desktop.QDBusInterface", return_value=iface):
            self.assertEqual(ctrl._playback_status(bus, "org.mpris.MediaPlayer2.spotify"), "Playing")
            self.assertEqual(ctrl._playback_status(bus, "org.mpris.MediaPlayer2.spotify"), "")

        def fake_status(_bus, service: str) -> str:
            return "Playing" if service.endswith("spotify") else "Paused"

        with (
            patch("desktop.QDBusConnection.sessionBus", return_value=bus),
            patch.object(
                ctrl,
                "_list_mpris_services",
                return_value=[
                    "org.mpris.MediaPlayer2.spotify",
                    "org.mpris.MediaPlayer2.vlc",
                ],
            ),
            patch.object(ctrl, "_playback_status", side_effect=fake_status),
            patch.object(ctrl, "_call_player", return_value=True) as mock_call,
        ):
            paused = ctrl.pause_playing()
            self.assertEqual(paused, ["org.mpris.MediaPlayer2.spotify"])
            # Calling pause_playing again does not duplicate already-paused service
            ctrl.pause_playing()
            self.assertEqual(ctrl._paused_services, ["org.mpris.MediaPlayer2.spotify"])

            mock_call.reset_mock()
            resumed = ctrl.resume_paused()
            self.assertEqual(resumed, ["org.mpris.MediaPlayer2.spotify"])
            mock_call.assert_called_once_with(bus, "org.mpris.MediaPlayer2.spotify", "Play")

            mock_call.reset_mock()
            self.assertEqual(ctrl.resume_paused(), [])
            mock_call.assert_not_called()

            # clear() discards remembered players
            ctrl.pause_playing()
            ctrl.clear()
            self.assertEqual(ctrl.resume_paused(), [])


class AppIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._tmp.name
        QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, self._tmp.name)

    def tearDown(self) -> None:
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _APP.processEvents()
        if self._prev_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._prev_xdg
        self._tmp.cleanup()

    def _new_window(self, devices=None, initial_mode=None, product_id=None) -> main.AirPodsManager:
        if devices is None:
            devices = [("AA:BB:CC:DD:EE:FF", "AirPods Pro")]
        with (
            patch("main.list_paired_devices", return_value=devices),
            patch("main.get_device_product_id", return_value=product_id),
        ):
            w = main.AirPodsManager(initial_mode=initial_mode)
        w.l2cap.stop_retries()
        return w

    def test_mode_buttons_have_equal_dimensions(self) -> None:
        prev_font = _APP.font()
        try:
            _APP.setFont(QFont("DejaVu Sans", 10))
            w = self._new_window()
            w.show()
            w.layout().activate()
            _APP.processEvents()

            # Check natural startup size, non-divisible-by-4 widths, and active/checked Transparency state
            w._on_status_changed("Waiting for AirPods... (case closed / disconnected)")
            for width in (w.width(), 443, 460, 461, 525):
                w.resize(width, 260)
                _APP.processEvents()
                sizes = {(btn.width(), btn.height()) for btn in w.mode_buttons.values()}
                self.assertEqual(len(sizes), 1, f"Buttons had uneven dimensions at width={width}: {sizes}")

            for btn in w.mode_buttons.values():
                btn.setEnabled(True)
            w._set_active_mode("Transparency")
            _APP.processEvents()
            sizes_checked = {(btn.width(), btn.height()) for btn in w.mode_buttons.values()}
            self.assertEqual(
                len(sizes_checked), 1, f"Checked Transparency caused uneven dimensions: {sizes_checked}"
            )
            bold_font = QFont(w.mode_buttons["Transparency"].font())
            bold_font.setBold(True)
            bold_text_w = QFontMetrics(bold_font).horizontalAdvance("Transparency")
            self.assertGreater(w.mode_buttons["Transparency"].width(), bold_text_w)

            w._shutdown_resources()
            w.deleteLater()
        finally:
            _APP.setFont(prev_font)

    def test_control_enable_disable_by_connection_and_generation(self) -> None:
        # 1. AirPods 2 (0x200F): no ANC/Transparency/Adaptive/Conversation Awareness even when connected
        w_gen2 = self._new_window(product_id=0x200F)
        self.assertEqual(w_gen2.device_model_lbl.text(), "Model: AirPods (2nd Gen)")
        self.assertEqual(w_gen2.mode_lbl.text(), "Mode: Not supported (AirPods (2nd Gen))")
        for btn in w_gen2.mode_buttons.values():
            self.assertFalse(btn.isEnabled())
        self.assertFalse(w_gen2.conv_chk.isEnabled())

        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        w_gen2.l2cap._on_connected(w_gen2.l2cap._connect_seq, s_app)
        s_dev.recv(1024)
        for btn in w_gen2.mode_buttons.values():
            self.assertFalse(btn.isEnabled())
        self.assertFalse(w_gen2.conv_chk.isEnabled())
        w_gen2.cycle_mode()  # no-op when no modes are supported
        s_dev.close()
        w_gen2._shutdown_resources()
        w_gen2.deleteLater()

        # 2. AirPods Pro 1 (0x200E): disabled while disconnected; Off/ANC/Transparency enabled when connected
        w_pro1 = self._new_window(product_id=0x200E)
        for btn in w_pro1.mode_buttons.values():
            self.assertFalse(btn.isEnabled())
        self.assertFalse(w_pro1.conv_chk.isEnabled())

        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        w_pro1.l2cap._on_connected(w_pro1.l2cap._connect_seq, s_app)
        s_dev.recv(1024)
        self.assertTrue(w_pro1.mode_buttons["Off"].isEnabled())
        self.assertTrue(w_pro1.mode_buttons["ANC"].isEnabled())
        self.assertTrue(w_pro1.mode_buttons["Transparency"].isEnabled())
        self.assertFalse(w_pro1.mode_buttons["Adaptive"].isEnabled())
        self.assertFalse(w_pro1.conv_chk.isEnabled())

        # cycle_mode skips unsupported Adaptive on Pro 1 (Transparency -> Off)
        w_pro1._select_mode("Transparency")
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["Transparency"])
        w_pro1.cycle_mode()
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["Off"])

        # Disconnect disables controls again
        w_pro1.l2cap._handle_disconnect()
        for btn in w_pro1.mode_buttons.values():
            self.assertFalse(btn.isEnabled())
        s_dev.close()
        w_pro1._shutdown_resources()
        w_pro1.deleteLater()

        # 3. AirPods Max (0x200A): single Headphones card, no Left/Right/Case cards
        w_max = self._new_window(product_id=0x200A)
        self.assertFalse(w_max._pod_cards[protocol.POD_SINGLE].isHidden())
        self.assertTrue(w_max._pod_cards[protocol.POD_LEFT].isHidden())
        self.assertTrue(w_max._pod_cards[protocol.POD_RIGHT].isHidden())
        self.assertTrue(w_max._pod_cards[protocol.POD_CASE].isHidden())
        w_max._update_battery({protocol.POD_RIGHT: (77, protocol.STATUS_DISCHARGING)})
        self.assertEqual(w_max._pod_labels[protocol.POD_SINGLE].text(), "77%")
        self.assertEqual(w_max.batt_lbl.text(), "Headphones: 77%")
        w_max._shutdown_resources()
        w_max.deleteLater()

    def test_cli_arg_parsing_and_socket_path(self) -> None:
        args = main._parse_args(["--mode", "ANC", "--cycle-mode", "--tray", "--debug", "--unknown-qt-flag"])
        self.assertEqual(args.mode, "anc")
        self.assertTrue(args.cycle_mode)
        self.assertTrue(args.tray)
        self.assertTrue(args.debug)
        self.assertTrue(cli.build_parser().parse_args(["--debug", "devices"]).debug)

        with patch("main.QStandardPaths.writableLocation", return_value="/run/user/1000"):
            self.assertEqual(
                main._single_instance_socket_path(),
                f"/run/user/1000/airpods-controller-{os.getuid()}",
            )
        fallback_cache = os.path.join(self._tmp.name, "cache-ipc")
        with patch("main.QStandardPaths.writableLocation", side_effect=["", fallback_cache]):
            sock_path = main._single_instance_socket_path()
        self.assertEqual(
            sock_path,
            os.path.join(fallback_cache, "ipc", f"airpods-controller-{os.getuid()}"),
        )
        self.assertEqual(os.stat(os.path.dirname(sock_path)).st_mode & 0o777, 0o700)

        # --version reports APP_VERSION cleanly on both GUI and CLI parsers
        for parser_fn in (lambda: main._parse_args(["--version"]), lambda: cli.build_parser().parse_args(["--version"])):
            ver_out = io.StringIO()
            with contextlib.redirect_stdout(ver_out), self.assertRaises(SystemExit) as cm:
                parser_fn()
            self.assertEqual(cm.exception.code, 0)
            self.assertIn(protocol.APP_VERSION, ver_out.getvalue())

        # Non-finite, negative, or huge CLI timeouts are rejected cleanly
        for bad_timeout in ("inf", "nan", "-1", "1e15"):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
                cli.build_parser().parse_args(["--timeout", bad_timeout, "status"])
            self.assertEqual(cm.exception.code, 2)

    def test_device_selection_and_refresh(self) -> None:
        w = self._new_window(
            devices=[
                ("11:11:11:11:11:11", "Keyboard"),
                ("22:22:22:22:22:22", "Florin's AirPods"),
            ]
        )
        self.assertEqual(w._selected_mac(), "22:22:22:22:22:22")
        w._update_battery({protocol.POD_LEFT: (85, protocol.STATUS_DISCHARGING)})
        self.assertTrue(w._has_battery)

        # Switching MAC via editable combo resets stale battery UI
        w.device_combo.setEditText("Custom (33:33:33:33:33:33)")
        self.assertEqual(w._selected_mac(), "33:33:33:33:33:33")
        with patch.object(w.l2cap, "connect_to") as mock_connect:
            w.connect_pods(force=True)
        self.assertFalse(w._has_battery)
        mock_connect.assert_called_once_with("33:33:33:33:33:33", force=True)

        # Empty paired-device list uses an inactive placeholder and does not poll or fallback to any MAC
        with (
            patch("main.list_paired_devices", return_value=[]),
            patch("main.get_device_product_id", return_value=None),
        ):
            w.refresh_devices()
        self.assertEqual(w._selected_mac(), "")
        self.assertEqual(w.device_combo.currentText(), main.NO_DEVICE_PLACEHOLDER)
        with patch.object(w.l2cap, "connect_to") as mock_connect:
            w.connect_pods()
        mock_connect.assert_not_called()
        self.assertEqual(w.batt_lbl.text(), main.NO_DEVICE_PLACEHOLDER)
        w._shutdown_resources()
        w.deleteLater()

    def test_format_pod_status_cards_and_settings_persistence(self) -> None:
        self.assertEqual(main.AirPodsManager._format_pod_status("L", None), "L: ?%")
        self.assertEqual(
            main.AirPodsManager._format_pod_status("L", (255, protocol.STATUS_DISCONNECTED)),
            "L: Disconnected",
        )
        self.assertEqual(
            main.AirPodsManager._format_pod_status("Case", (0, protocol.STATUS_DISCONNECTED)),
            "Case: Disconnected",
        )
        self.assertEqual(
            main.AirPodsManager._format_pod_status("L", (50, protocol.STATUS_DISCONNECTED)),
            "L: 50% (Disconnected)",
        )
        self.assertEqual(
            main.AirPodsManager._format_pod_status("R", (85, protocol.STATUS_CHARGING)),
            'R: <span style="color: #22c55e;">85% ⚡</span>',
        )

        w1 = self._new_window()
        w1.autopause_chk.setChecked(False)
        w1.low_batt_chk.setChecked(False)
        w1._update_battery(
            {
                protocol.POD_LEFT: (15, protocol.STATUS_DISCHARGING),
                protocol.POD_RIGHT: (90, protocol.STATUS_CHARGING),
                protocol.POD_CASE: (255, protocol.STATUS_DISCONNECTED),
            }
        )
        self.assertEqual(w1._pod_labels[protocol.POD_LEFT].text(), "15%")
        self.assertIn("90% ⚡", w1._pod_labels[protocol.POD_RIGHT].text())
        self.assertEqual(w1._pod_labels[protocol.POD_CASE].text(), "Disconnected")
        w1._shutdown_resources()
        w1.deleteLater()

        # Preference toggles persist across restarts
        w2 = self._new_window()
        self.assertFalse(w2.autopause_chk.isChecked())
        self.assertFalse(w2.low_batt_chk.isChecked())
        w2._shutdown_resources()
        w2.deleteLater()

    def test_handshake_battery_cards_case_cache_and_mode_persistence(self) -> None:
        w1 = self._new_window()
        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        w1.l2cap._on_connected(w1.l2cap._connect_seq, s_app)
        self.assertEqual(s_dev.recv(1024), protocol.HANDSHAKE_PACKET)

        s_dev.send(b"\x01\x00\x04\x00\x01\x00\x02\x00")
        w1.l2cap._on_data()
        self.assertEqual(s_dev.recv(1024), protocol.SET_FEATURES_PACKET)

        s_dev.send(b"\x04\x00\x04\x00\x2b\x00\x00")
        w1.l2cap._on_data()
        self.assertEqual(s_dev.recv(1024), protocol.NOTIFY_REQ_PACKET)

        # Battery packet updates summary label, pod cards, and caches Case level (50%)
        s_dev.send(
            b"\x04\x00\x04\x00\x04\x00\x03"
            b"\x04\x00\x50\x02\x00"
            b"\x02\x00\x5a\x01\x00"
            b"\x08\x00\x32\x01\x00"
        )
        w1.l2cap._on_data()
        self.assertEqual(w1._pod_bars[protocol.POD_LEFT].value(), 80)
        self.assertEqual(w1._pod_bars[protocol.POD_RIGHT].value(), 90)
        self.assertEqual(w1._pod_bars[protocol.POD_CASE].value(), 50)
        self.assertIn("90% ⚡", w1.batt_lbl.text())

        # Subsequent packet without Case retains cached 50% as discharging
        s_dev.send(b"\x04\x00\x04\x00\x04\x00\x02\x04\x00\x4b\x02\x00\x02\x00\x55\x02\x00")
        w1.l2cap._on_data()
        self.assertEqual(w1._pod_bars[protocol.POD_CASE].value(), 50)
        self.assertEqual(w1._pod_labels[protocol.POD_CASE].text(), "50%")

        # Mode packet & cycle-mode via IPC
        s_dev.send(protocol.MODE_PACKETS["Off"])
        w1.l2cap._on_data()
        self.assertEqual(w1.mode_lbl.text(), "Mode: Off")
        w1.handle_ipc_command("CYCLE")
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["ANC"])
        self.assertEqual(w1.mode_lbl.text(), "Mode: ANC")

        # Conversation Awareness notification
        s_dev.send(protocol.CONVERSATION_PACKETS[True])
        w1.l2cap._on_data()
        self.assertTrue(w1.conv_chk.isChecked())

        w1._shutdown_resources()
        s_dev.close()
        w1.deleteLater()

        # Second instance restores persisted ANC mode; clicking disabled button while disconnected keeps it
        w2 = self._new_window()
        self.assertEqual(w2.mode_lbl.text(), "Mode: ANC (Last known)")
        self.assertTrue(w2.mode_buttons["ANC"].isChecked())
        w2._select_mode("Adaptive")
        self.assertEqual(w2.mode_lbl.text(), "Mode: ANC (Last known)")
        self.assertTrue(w2.mode_buttons["ANC"].isChecked())
        w2._shutdown_resources()
        w2.deleteLater()

    def test_qlocalserver_ipc_dispatch_and_tray_close_behavior(self) -> None:
        w = self._new_window()
        sock_name = os.path.join(self._tmp.name, "test-airpods-ipc.sock")
        QLocalServer.removeServer(sock_name)
        server = QLocalServer()
        self.assertTrue(server.listen(sock_name))
        server.newConnection.connect(lambda: main._handle_ipc_connections(w, server))

        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        w.l2cap._on_connected(w.l2cap._connect_seq, s_app)
        s_dev.recv(1024)

        client = QLocalSocket()
        client.connectToServer(sock_name)
        self.assertTrue(client.waitForConnected(500))
        client.write(b"MODE:transparency\n")
        client.waitForBytesWritten(500)
        client.disconnectFromServer()

        QTimer.singleShot(50, _APP.quit)
        _APP.exec()
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["Transparency"])
        self.assertEqual(w.mode_lbl.text(), "Mode: Transparency")

        # Tray tooltip formatting & minimize-to-tray closeEvent behavior
        mock_tray = MagicMock()
        mock_tray.isVisible.return_value = True
        w.tray = mock_tray
        w._update_battery({protocol.POD_LEFT: (80, protocol.STATUS_DISCHARGING)})
        mock_tray.setToolTip.assert_called()
        tooltip = mock_tray.setToolTip.call_args[0][0]
        self.assertIn("AirPods Controller (Transparency)", tooltip)
        self.assertIn("L: 80%", tooltip)

        # IPC reads are capped at MAX_IPC_PAYLOAD_BYTES and sockets are scheduled for deletion
        mock_conn = MagicMock()
        mock_conn.bytesAvailable.return_value = 1
        mock_conn.read.return_value = b"CYCLE\n"
        mock_srv = MagicMock()
        mock_srv.hasPendingConnections.side_effect = [True, False]
        mock_srv.nextPendingConnection.return_value = mock_conn
        main._handle_ipc_connections(w, mock_srv)
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["Adaptive"])
        mock_conn.read.assert_called_once_with(main.MAX_IPC_PAYLOAD_BYTES)
        mock_conn.close.assert_called_once()
        mock_conn.deleteLater.assert_called_once()

        # Async IPC path does not block on waitForReadyRead when bytes arrive via readyRead
        async_conn = MagicMock()
        async_conn.bytesAvailable.return_value = 0
        async_conn.state.return_value = QLocalSocket.LocalSocketState.ConnectedState
        async_conn.read.return_value = b"MODE:anc\n"
        async_srv = MagicMock()
        async_srv.hasPendingConnections.side_effect = [True, False]
        async_srv.nextPendingConnection.return_value = async_conn
        main._handle_ipc_connections(w, async_srv)
        async_conn.waitForReadyRead.assert_not_called()
        cb = async_conn.readyRead.connect.call_args[0][0]
        cb()
        self.assertEqual(s_dev.recv(1024), protocol.MODE_PACKETS["ANC"])
        async_conn.close.assert_called_once()
        async_conn.deleteLater.assert_called_once()

        w.show()
        ev = QCloseEvent()
        w.closeEvent(ev)
        self.assertFalse(ev.isAccepted())
        self.assertFalse(w.isVisible())

        w._quitting = True
        ev2 = QCloseEvent()
        w.closeEvent(ev2)
        self.assertTrue(ev2.isAccepted())

        w._shutdown_resources()
        w.hide()
        server.close()
        s_dev.close()
        w.deleteLater()

    def test_stale_connect_seq_invalid_mac_and_html_escape(self) -> None:
        w = self._new_window()
        w.device_combo.setEditText("invalid-mac")
        w.connect_pods(force=True)
        self.assertEqual(w.batt_lbl.text(), "Invalid Bluetooth MAC address")

        w._on_status_changed("<b>err</b>")
        self.assertEqual(w.batt_lbl.text(), "&lt;b&gt;err&lt;/b&gt;")

        w._has_battery = True
        w.batt_lbl.setText("L: 80%")
        w._on_status_changed("Disconnected")
        self.assertEqual(w.batt_lbl.text(), "L: 80%")

        s_stale, s_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        w.l2cap._connect_seq = 10
        w.l2cap._on_connected(9, s_stale)
        self.assertFalse(w.l2cap.is_connected())
        self.assertEqual(s_stale.fileno(), -1)
        s_peer.close()
        w._shutdown_resources()
        w.deleteLater()

    def test_low_battery_hysteresis_and_ear_detection_mpris(self) -> None:
        w = self._new_window()
        with patch.object(w, "_notify") as mock_notify:
            w._update_battery({protocol.POD_LEFT: (15, protocol.STATUS_DISCHARGING)})
            mock_notify.assert_called_once_with("AirPods Low Battery", "Left battery is at 15%.")
            w._update_battery({protocol.POD_LEFT: (14, protocol.STATUS_DISCHARGING)})
            self.assertEqual(mock_notify.call_count, 1)
            w._update_battery({protocol.POD_LEFT: (26, protocol.STATUS_CHARGING)})
            w._update_battery({protocol.POD_LEFT: (18, protocol.STATUS_DISCHARGING)})
            self.assertEqual(mock_notify.call_count, 2)

            # Unauthenticated BLE battery readings must not trigger low-battery notifications
            w._low_notified.clear()
            w._update_battery({protocol.POD_LEFT: (10, protocol.STATUS_DISCHARGING)}, is_ble=True)
            self.assertEqual(mock_notify.call_count, 2)

        with (
            patch.object(w.mpris, "pause_playing") as mock_pause,
            patch.object(w.mpris, "resume_paused") as mock_resume,
        ):
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_IN_EAR))
            mock_pause.assert_not_called()
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_OUT_OF_EAR))
            mock_pause.assert_called_once()
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_IN_EAR))
            mock_resume.assert_called_once()

            w._last_ears = None
            mock_pause.reset_mock()
            mock_resume.reset_mock()
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_IN_CASE))
            w._on_ear_detection((protocol.EAR_OUT_OF_EAR, protocol.EAR_IN_CASE))
            mock_pause.assert_called_once()
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_IN_CASE))
            mock_resume.assert_called_once()

            mock_pause.reset_mock()
            w._last_ears = None
            w._on_ear_detection((protocol.EAR_IN_EAR, protocol.EAR_OUT_OF_EAR))
            mock_pause.assert_called_once()

        w._shutdown_resources()
        w.deleteLater()

    def test_ble_rssi_filter_and_model_detection_fallback(self) -> None:
        w = self._new_window(product_id=None)
        # Both weak (RSSI < -75) and unknown/cached (RSSI == 0) BLE frames are rejected
        for rssi in (-90, 0):
            filtered_info = MagicMock()
            filtered_info.rssi.return_value = rssi
            filtered_info.manufacturerData.return_value = b"\x07\x19\x00\x00\x00\x20\x98\x05" + b"\x00" * 19
            w.ble_watcher._on_device(filtered_info)
            self.assertEqual(w.batt_lbl.text(), "Battery: Disconnected")

        # Near BLE packet for AirPods 1st Gen (0x2002 -> bytes 0x02, 0x20) updates model & disables modes
        near_info = MagicMock()
        near_info.rssi.return_value = -50
        near_info.manufacturerData.return_value = b"\x07\x19\x01\x02\x20\x20\x98\x05" + b"\x00" * 19
        w.ble_watcher._on_device(near_info)
        self.assertEqual(w.batt_lbl.text(), "L: 80% | R: 90% | Case: 50% (BLE)")
        self.assertEqual(w.device_model_lbl.text(), "Model: AirPods (1st Gen)")
        self.assertEqual(w.mode_lbl.text(), "Mode: Not supported (AirPods (1st Gen))")
        # Passive BLE must not poison _last_case
        self.assertIsNone(w._last_case)
        w._shutdown_resources()
        w.deleteLater()

        # Passive BLE frames are ignored when no device is selected or when BlueZ-confirmed model mismatches
        w_empty = self._new_window(devices=[], product_id=None)
        w_empty.ble_watcher._on_device(near_info)
        self.assertEqual(w_empty.batt_lbl.text(), main.NO_DEVICE_PLACEHOLDER)
        w_empty._shutdown_resources()
        w_empty.deleteLater()

        w_pro2 = self._new_window(product_id=0x2024)
        w_pro2.ble_watcher._on_device(near_info)
        self.assertEqual(w_pro2.batt_lbl.text(), "Battery: Disconnected")
        w_pro2._shutdown_resources()
        w_pro2.deleteLater()

    def test_conversation_awareness_reverts_on_send_failure(self) -> None:
        w = self._new_window(product_id=0x2024)
        w._sync_conversation_awareness(False)
        # Simulate Qt toggling checkbox to True before clicked(True) fires while send fails
        w.conv_chk.setChecked(True)
        with patch.object(w.l2cap, "send_packet", return_value=False):
            w._toggle_conversation_awareness(True)
        self.assertFalse(w.conv_chk.isChecked())
        if w._tray_conv_action is not None:
            self.assertFalse(w._tray_conv_action.isChecked())
        w._shutdown_resources()
        w.deleteLater()

    def test_ble_case_fallback_when_single_bud_inserted_over_l2cap(self) -> None:
        w = self._new_window(product_id=0x2014)
        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        with patch.object(w.ble_watcher, "start") as mock_ble_start, patch.object(
            w.ble_watcher, "stop"
        ) as mock_ble_stop:
            w.l2cap._on_connected(w.l2cap._connect_seq, s_app)
            s_dev.recv(1024)
            mock_ble_start.reset_mock()
            mock_ble_stop.reset_mock()

            # Both buds discharging with Case (0, DISCONNECTED) checks EAR_IN_CASE without crashing
            w._last_ears = (protocol.EAR_IN_EAR, protocol.EAR_IN_EAR)
            w._update_battery(
                {
                    protocol.POD_LEFT: (78, protocol.STATUS_DISCHARGING),
                    protocol.POD_RIGHT: (85, protocol.STATUS_DISCHARGING),
                    protocol.POD_CASE: (0, protocol.STATUS_DISCONNECTED),
                }
            )
            self.assertFalse(w._waiting_for_ble_case)

            # Non-charging bud with EAR_IN_CASE still triggers BLE case fallback
            mock_ble_start.reset_mock()
            w._last_ears = (protocol.EAR_IN_EAR, protocol.EAR_IN_CASE)
            w._update_battery(
                {
                    protocol.POD_LEFT: (78, protocol.STATUS_DISCHARGING),
                    protocol.POD_RIGHT: (85, protocol.STATUS_DISCHARGING),
                    protocol.POD_CASE: (0, protocol.STATUS_DISCONNECTED),
                }
            )
            self.assertTrue(w._waiting_for_ble_case)
            mock_ble_start.assert_called_once()
            w._stop_ble_case_fallback()
            w._last_case = None

            # Single bud inserted: L2CAP reports Right charging and Case (255, DISCONNECTED)
            mock_ble_start.reset_mock()
            mock_ble_stop.reset_mock()
            w._update_battery(
                {
                    protocol.POD_LEFT: (83, protocol.STATUS_DISCHARGING),
                    protocol.POD_RIGHT: (91, protocol.STATUS_CHARGING),
                    protocol.POD_CASE: (255, protocol.STATUS_DISCONNECTED),
                }
            )
            self.assertTrue(w._waiting_for_ble_case)
            self.assertTrue(w._case_refresh_timer.isActive())
            mock_ble_start.assert_called_once()

            # Delayed NOTIFY_REQ refresh fires once when Case battery is still unavailable
            w._request_case_battery_refresh()
            self.assertEqual(s_dev.recv(1024), protocol.NOTIFY_REQ_PACKET)

            # Mismatched AirPods model BLE frame (0x200E != 0x2014) is ignored while L2CAP is active
            other_info = MagicMock()
            other_info.rssi.return_value = -50
            other_info.manufacturerData.return_value = b"\x07\x19\x01\x0e\x20\x20\x11\x25" + b"\x00" * 19
            w.ble_watcher._on_device(other_info)
            self.assertTrue(w._waiting_for_ble_case)
            self.assertIsNone(w._last_case)

            # Matching Pro 2 (0x2014 -> bytes 0x14, 0x20) BLE frame fills Case without overwriting L/R
            match_info = MagicMock()
            match_info.rssi.return_value = -48
            match_info.manufacturerData.return_value = b"\x07\x19\x01\x14\x20\x20\x56\x49" + b"\x00" * 19
            w.ble_watcher._on_device(match_info)
            self.assertFalse(w._waiting_for_ble_case)
            self.assertFalse(w._case_refresh_timer.isActive())
            mock_ble_stop.assert_called_once()
            self.assertEqual(w._last_case, (90, protocol.STATUS_CHARGING))
            self.assertEqual(w._pod_labels[protocol.POD_LEFT].text(), "83%")
            self.assertIn("91% ⚡", w._pod_labels[protocol.POD_RIGHT].text())
            self.assertIn("90% ⚡", w._pod_labels[protocol.POD_CASE].text())
            self.assertNotIn("(BLE)", w.batt_lbl.text())

        w._shutdown_resources()
        s_dev.close()
        w.deleteLater()

        # Icon loader falls back to SVG asset even when system theme icon is null (Flatpak sandbox)
        from PySide6.QtGui import QIcon

        with patch("main.QIcon.fromTheme", return_value=QIcon()):
            icon = main.AirPodsManager._load_app_icon()
        self.assertFalse(icon.isNull())

    def test_system_color_scheme_palette_sync(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QPalette

        original_palette = QPalette(_APP.palette())
        try:
            light_native = QPalette()
            light_native.setColor(QPalette.ColorRole.Window, QColor("#d6d2d0"))
            light_native.setColor(QPalette.ColorRole.WindowText, QColor("#000000"))
            _APP.setPalette(light_native)

            main._apply_system_color_scheme(_APP, light_native, Qt.ColorScheme.Dark)
            self.assertLess(_APP.palette().color(QPalette.ColorRole.Window).lightness(), 128)
            self.assertGreater(_APP.palette().color(QPalette.ColorRole.WindowText).lightness(), 128)

            main._apply_system_color_scheme(_APP, light_native, Qt.ColorScheme.Light)
            self.assertEqual(_APP.palette().color(QPalette.ColorRole.Window).name(), "#d6d2d0")

            # Native dark palettes (e.g. host KDE theme) must not be overridden
            dark_native = QPalette()
            dark_native.setColor(QPalette.ColorRole.Window, QColor("#121314"))
            _APP.setPalette(dark_native)
            main._apply_system_color_scheme(_APP, dark_native, Qt.ColorScheme.Dark)
            self.assertEqual(_APP.palette().color(QPalette.ColorRole.Window).name(), "#121314")
        finally:
            _APP.setPalette(original_palette)

    def test_flatpak_autostart_preference_sync_and_revert(self) -> None:
        with patch("main.is_flatpak", return_value=True):
            w = self._new_window()
            self.assertFalse(w.autostart_chk.isChecked())

            with patch("main.set_autostart_enabled", return_value=True) as mock_set:
                w.autostart_chk.setChecked(True)
            mock_set.assert_called_once()
            self.assertTrue(w._read_bool_setting("prefs/autostart", False))

            with patch("main.set_autostart_enabled", return_value=False):
                w.autostart_chk.setChecked(False)
            self.assertTrue(w.autostart_chk.isChecked())
            self.assertTrue(w._read_bool_setting("prefs/autostart", False))
            w._shutdown_resources()
            w.deleteLater()

            w2 = self._new_window()
            self.assertTrue(w2.autostart_chk.isChecked())
            w2._shutdown_resources()
            w2.deleteLater()


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_quit_on_last = _APP.quitOnLastWindowClosed()
        _APP.setQuitOnLastWindowClosed(False)
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _APP.processEvents()

    def tearDown(self) -> None:
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _APP.processEvents()
        _APP.setQuitOnLastWindowClosed(self._prev_quit_on_last)

    def test_cli_does_not_import_widgets_and_resolves_target(self) -> None:
        tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertFalse(any("QtWidgets" in mod or "QtGui" in mod for mod in imported))
        self.assertNotIn("main", imported)

        devices = [
            ("11:22:33:44:55:66", "Keyboard"),
            ("AA:BB:CC:DD:EE:FF", "Florin's AirPods"),
        ]
        self.assertEqual(
            cli.resolve_target_device(None, devices=devices),
            ("AA:BB:CC:DD:EE:FF", "Florin's AirPods"),
        )
        self.assertEqual(
            cli.resolve_target_device("11:22:33:44:55:66", devices=devices),
            ("11:22:33:44:55:66", "Keyboard"),
        )
        self.assertIsNone(cli.resolve_target_device("invalid-mac", devices=devices))
        self.assertIsNone(cli.resolve_target_device(None, devices=[]))

    def test_cli_devices_json_and_text(self) -> None:
        stdout = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "My AirPods")]),
            patch("cli.get_device_product_id", return_value=0x2024),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.run_cli(["--json", "devices"])
        self.assertEqual(code, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(
            parsed,
            [
                {
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "name": "My AirPods",
                    "product_id": "0x2024",
                    "model": "AirPods Pro 2 (USB-C)",
                }
            ],
        )

    def test_cli_status_mode_cycle_and_generation_gating(self) -> None:
        # 1. status --json over simulated L2CAP socketpair
        s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app.setblocking(False)
        client1 = bluetooth.L2CAPClient()

        def fake_connect_to(mac: str, force: bool = False) -> None:
            client1._on_connected(client1._connect_seq, s_app)
            s_dev.recv(1024)
            s_dev.send(
                b"\x04\x00\x04\x00\x04\x00\x03"
                b"\x04\x00\x50\x02\x00"
                b"\x02\x00\x5a\x01\x00"
                b"\x08\x00\x32\x02\x00"
            )
            s_dev.send(protocol.MODE_PACKETS["Transparency"])
            s_dev.send(b"\x04\x00\x04\x00\x06\x00\x00\x01")
            s_dev.send(protocol.CONVERSATION_PACKETS[True])
            QTimer.singleShot(10, client1._on_data)

        stdout = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro")]),
            patch("cli.get_device_product_id", return_value=0x2024),
            patch.object(client1, "connect_to", side_effect=fake_connect_to),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.run_cli(["--json", "--timeout", "2", "status"], client_factory=lambda: client1)
        s_dev.close()
        self.assertEqual(code, 0)
        status_data = json.loads(stdout.getvalue())
        self.assertEqual(status_data["model"], "AirPods Pro 2 (USB-C)")
        self.assertEqual(status_data["mode"], "Transparency")
        self.assertEqual(status_data["battery"]["left"]["level"], 80)
        self.assertTrue(status_data["battery"]["right"]["charging"])
        self.assertEqual(status_data["ear_detection"]["secondary"], "out_of_ear")
        self.assertTrue(status_data["conversation_awareness"])

        # 2. Unsupported mode/conversation rejected cleanly for AirPods Pro 1 (0x200E) and closes resources
        stderr = io.StringIO()
        pro1_clients: list[bluetooth.L2CAPClient] = []

        def make_pro1_client() -> bluetooth.L2CAPClient:
            c = bluetooth.L2CAPClient()
            pro1_clients.append(c)
            return c

        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 1")]),
            patch("cli.get_device_product_id", return_value=0x200E),
            contextlib.redirect_stderr(stderr),
        ):
            code_mode = cli.run_cli(["mode", "adaptive"], client_factory=make_pro1_client)
            code_conv = cli.run_cli(["conversation", "on"], client_factory=make_pro1_client)
        self.assertEqual(code_mode, 1)
        self.assertEqual(code_conv, 1)
        self.assertIn("not supported", stderr.getvalue())
        self.assertTrue(all(c._closed for c in pro1_clients))

        # 3. cycle skips Adaptive on AirPods Pro 1 (Transparency -> Off)
        s_app2, s_dev2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app2.setblocking(False)
        client2 = bluetooth.L2CAPClient()

        def fake_connect_cycle(mac: str, force: bool = False) -> None:
            client2._on_connected(client2._connect_seq, s_app2)
            s_dev2.recv(1024)
            s_dev2.send(protocol.MODE_PACKETS["Transparency"])
            QTimer.singleShot(10, client2._on_data)

        stdout2 = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 1")]),
            patch("cli.get_device_product_id", return_value=0x200E),
            patch.object(client2, "connect_to", side_effect=fake_connect_cycle),
            contextlib.redirect_stdout(stdout2),
        ):
            code_cycle = cli.run_cli(
                ["--json", "--timeout", "2", "cycle"],
                client_factory=lambda: client2,
            )
        self.assertEqual(code_cycle, 0)
        self.assertEqual(s_dev2.recv(1024), protocol.MODE_PACKETS["Off"])
        self.assertEqual(json.loads(stdout2.getvalue())["mode"], "Off")
        s_dev2.close()

    def test_cli_mode_conversation_watch_and_timeout(self) -> None:
        # 1. mode anc and conversation on send exact AAP packets
        for argv, expected_pkt, key, expected_val in (
            (["--json", "--timeout", "2", "mode", "anc"], protocol.MODE_PACKETS["ANC"], "mode", "ANC"),
            (
                ["--json", "--timeout", "2", "conversation", "on"],
                protocol.CONVERSATION_PACKETS[True],
                "conversation_awareness",
                True,
            ),
        ):
            s_app, s_dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            s_app.setblocking(False)
            client = bluetooth.L2CAPClient()

            def fake_conn(mac: str, force: bool = False, c=client, sa=s_app, sd=s_dev) -> None:
                c._on_connected(c._connect_seq, sa)
                sd.recv(1024)

            stdout = io.StringIO()
            try:
                with (
                    patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 2")]),
                    patch("cli.get_device_product_id", return_value=0x2024),
                    patch("bluetooth.HANDSHAKE_FALLBACK_MS", 50),
                    patch("cli.HANDSHAKE_SETTLE_MS", 150),
                    patch.object(client, "connect_to", side_effect=fake_conn),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = cli.run_cli(argv, client_factory=lambda c=client: c)
                self.assertEqual(code, 0)
                received: list[bytes] = []
                s_dev.setblocking(False)
                while True:
                    try:
                        chunk = s_dev.recv(1024)
                        if not chunk:
                            break
                        received.append(chunk)
                    except BlockingIOError:
                        break
                self.assertIn(protocol.SET_FEATURES_PACKET, received)
                self.assertIn(protocol.NOTIFY_REQ_PACKET, received)
                self.assertEqual(received[-1], expected_pkt)
                self.assertEqual(json.loads(stdout.getvalue())[key], expected_val)
            finally:
                s_dev.close()

        # 2. watch streams NDJSON events and stops cleanly on disconnect/finish
        s_app_w, s_dev_w = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        s_app_w.setblocking(False)
        client_w = bluetooth.L2CAPClient()

        def fake_watch_conn(mac: str, force: bool = False) -> None:
            client_w._on_connected(client_w._connect_seq, s_app_w)
            s_dev_w.recv(1024)
            s_dev_w.send(protocol.MODE_PACKETS["Adaptive"])
            QTimer.singleShot(10, client_w._on_data)
            QTimer.singleShot(40, s_dev_w.close)
            QTimer.singleShot(60, client_w._on_data)

        stdout_w = io.StringIO()
        stderr_w = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 2")]),
            patch("cli.get_device_product_id", return_value=0x2024),
            patch.object(client_w, "connect_to", side_effect=fake_watch_conn),
            contextlib.redirect_stdout(stdout_w),
            contextlib.redirect_stderr(stderr_w),
        ):
            code_w = cli.run_cli(["--json", "watch"], client_factory=lambda: client_w)
        self.assertEqual(code_w, 1)
        events = [json.loads(line) for line in stdout_w.getvalue().splitlines() if line.strip()]
        self.assertEqual(events[0]["event"], "connected")
        self.assertEqual(events[1], {"event": "mode", "data": "Adaptive"})

        # 3. Connection timeout returns non-zero exit code with error on stderr
        client_t = bluetooth.L2CAPClient()
        stderr_t = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 2")]),
            patch("cli.get_device_product_id", return_value=0x2024),
            patch.object(client_t, "connect_to"),
            contextlib.redirect_stderr(stderr_t),
        ):
            code_t = cli.run_cli(["--timeout", "0.05", "status"], client_factory=lambda: client_t)
        self.assertEqual(code_t, 1)
        self.assertIn("Timed out", stderr_t.getvalue())


class PackagingTests(unittest.TestCase):
    def test_flathub_manifest_metainfo_desktop_and_svg_consistency(self) -> None:
        root = Path(__file__).resolve().parent.parent
        app_id = main.APP_ID

        # LICENSE file exists and is MIT
        license_text = (root / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)

        # SVG icon is valid XML
        svg_root = ET.parse(root / "airpods.svg").getroot()
        self.assertTrue(svg_root.tag.endswith("svg"))

        # .desktop matches APP_ID and launches airpods-controller
        desktop_text = (root / f"{app_id}.desktop").read_text(encoding="utf-8")
        self.assertIn("Name=AirPods Controller", desktop_text)
        self.assertIn("Exec=airpods-controller", desktop_text)
        self.assertIn(f"Icon={app_id}", desktop_text)
        self.assertIn(f"StartupWMClass={app_id}", desktop_text)

        # AppStream metainfo XML matches APP_ID, LICENSE, desktop-id, APP_VERSION, and GitHub URL
        meta_root = ET.parse(root / f"{app_id}.metainfo.xml").getroot()
        self.assertEqual(meta_root.findtext("id"), app_id)
        self.assertEqual(meta_root.findtext("name"), "AirPods Controller")
        self.assertEqual(meta_root.findtext("project_license"), "MIT")
        self.assertEqual(meta_root.findtext("launchable"), f"{app_id}.desktop")
        self.assertIsNotNone(meta_root.find("screenshots/screenshot/image"))
        self.assertTrue((root / "screenshots" / "main.png").is_file())
        self.assertIn("TincaFlorin/airpods-controller", meta_root.findtext("url[@type='homepage']") or "")
        latest_release = meta_root.find("releases/release")
        self.assertIsNotNone(latest_release)
        self.assertEqual(latest_release.attrib.get("version"), protocol.APP_VERSION)

        # Flathub manifest bundles krb5, PySide6-Essentials + PySide6-Addons, APP_VERSION tag, and all scripts
        manifest_text = (root / f"{app_id}.yml").read_text(encoding="utf-8")
        self.assertIn(f"app-id: {app_id}", manifest_text)
        self.assertIn(f"tag: v{protocol.APP_VERSION}", manifest_text)
        self.assertIn(f"StartupWMClass={app_id}", (root / "install.sh").read_text(encoding="utf-8"))
        self.assertIn("runtime: org.freedesktop.Platform", manifest_text)
        self.assertIn("command: airpods-controller", manifest_text)
        self.assertIn("--allow=bluetooth", manifest_text)
        self.assertIn("--system-talk-name=org.bluez", manifest_text)
        self.assertNotIn("--socket=session-bus", manifest_text)
        self.assertNotIn("--socket=system-bus", manifest_text)
        self.assertIn("name: krb5", manifest_text)
        self.assertIn("-std=gnu17", manifest_text)
        self.assertIn("PySide6-Essentials==", manifest_text)
        self.assertIn("PySide6-Addons==", manifest_text)
        self.assertIn("manylinux_2_34_x86_64.whl", manifest_text)
        for mod in ("src/main.py", "src/cli.py", "src/bluetooth.py", "src/desktop.py", "src/protocol.py"):
            self.assertIn(mod, manifest_text)
            self.assertTrue((root / mod).is_file())

        # CI workflow uses least-privilege top-level read permissions
        wf_text = (root / ".github" / "workflows" / "flatpak-repo.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", wf_text)


if __name__ == "__main__":
    unittest.main()
