"""Offline unit tests for protocol parsing, Bluetooth transport, desktop helpers, and GUI."""

import ast
import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QSettings, QTimer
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
        self.assertIsNone(protocol.parse_aap_battery(b"\x00" * 15))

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

    def test_l2cap_connect_worker_success_and_failure(self) -> None:
        client = bluetooth.L2CAPClient()
        ready_events: list[tuple[int, object]] = []
        failed_events: list[tuple[int, str]] = []
        client._socket_ready.connect(lambda seq, s: ready_events.append((seq, s)))
        client._connect_failed.connect(lambda seq, err: failed_events.append((seq, err)))

        mock_sock = MagicMock()
        with patch("bluetooth.socket.socket", return_value=mock_sock):
            client._connect_worker("AA:BB:CC:DD:EE:FF", 7)
        mock_sock.settimeout.assert_called_once_with(bluetooth.SOCKET_TIMEOUT_SEC)
        mock_sock.connect.assert_called_once_with(("AA:BB:CC:DD:EE:FF", protocol.AAP_PSM))
        mock_sock.setblocking.assert_called_once_with(False)
        self.assertEqual(ready_events, [(7, mock_sock)])

        failing_sock = MagicMock()
        failing_sock.connect.side_effect = OSError("Host is down")
        with patch("bluetooth.socket.socket", return_value=failing_sock):
            client._connect_worker("AA:BB:CC:DD:EE:FF", 8)
        failing_sock.close.assert_called_once()
        self.assertEqual(failed_events, [(8, "Host is down")])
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

        # BlockingIOError on empty non-blocking recv does not disconnect
        client._on_data()
        self.assertTrue(client.is_connected())

        # Peer EOF triggers _handle_disconnect
        s_dev.close()
        client._on_data()
        self.assertFalse(client.is_connected())
        self.assertEqual(len(disconnected), 1)

        # send_packet OSError triggers disconnect
        fake_sock = MagicMock()
        fake_sock.fileno.return_value = 0
        fake_sock.send.side_effect = OSError("broken pipe")
        client.sock = fake_sock
        self.assertFalse(client.send_packet(b"\x01"))
        self.assertFalse(client.is_connected())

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

    def test_send_desktop_notification(self) -> None:
        with patch("desktop.subprocess.Popen") as mock_popen:
            self.assertTrue(desktop.send_desktop_notification("Title", "Body"))
            mock_popen.assert_called_once()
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
        args = main._parse_args(["--mode", "ANC", "--cycle-mode", "--tray", "--unknown-qt-flag"])
        self.assertEqual(args.mode, "anc")
        self.assertTrue(args.cycle_mode)
        self.assertTrue(args.tray)

        with patch("main.QStandardPaths.writableLocation", return_value="/run/user/1000"):
            self.assertEqual(
                main._single_instance_socket_path(),
                f"/run/user/1000/airpods-controller-{os.getuid()}",
            )
        with patch("main.QStandardPaths.writableLocation", return_value=""):
            self.assertEqual(
                main._single_instance_socket_path(),
                f"airpods-controller-{os.getuid()}",
            )

    def test_device_selection_and_refresh(self) -> None:
        w = self._new_window(
            devices=[
                ("11:11:11:11:11:11", "Keyboard"),
                ("22:22:22:22:22:22", "Florin's AirPods"),
            ]
        )
        self.assertEqual(w._selected_mac(), "22:22:22:22:22:22")

        w.device_combo.setEditText("Custom (33:33:33:33:33:33)")
        self.assertEqual(w._selected_mac(), "33:33:33:33:33:33")

        with (
            patch("main.list_paired_devices", return_value=[]),
            patch("main.get_device_product_id", return_value=None),
        ):
            w.refresh_devices()
        self.assertEqual(w._selected_mac(), w.default_mac)
        w._shutdown_resources()
        w.deleteLater()

    def test_format_pod_status_cards_and_settings_persistence(self) -> None:
        self.assertEqual(main.AirPodsManager._format_pod_status("L", None), "L: ?%")
        self.assertEqual(
            main.AirPodsManager._format_pod_status("L", (255, protocol.STATUS_DISCONNECTED)),
            "L: Disconnected",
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

        w.show()
        ev = QCloseEvent()
        w.closeEvent(ev)
        self.assertFalse(ev.isAccepted())
        self.assertFalse(w.isVisible())

        w._quitting = True
        ev2 = QCloseEvent()
        w.closeEvent(ev2)
        self.assertTrue(ev2.isAccepted())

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
        weak_info = MagicMock()
        weak_info.rssi.return_value = -90
        weak_info.manufacturerData.return_value = b"\x07\x19\x00\x00\x00\x20\x98\x05" + b"\x00" * 19
        w.ble_watcher._on_device(weak_info)
        self.assertEqual(w.batt_lbl.text(), "Battery: Disconnected")

        # Near BLE packet for AirPods 1st Gen (0x2002 -> bytes 0x02, 0x20) updates model & disables modes
        near_info = MagicMock()
        near_info.rssi.return_value = -50
        near_info.manufacturerData.return_value = b"\x07\x19\x01\x02\x20\x20\x98\x05" + b"\x00" * 19
        w.ble_watcher._on_device(near_info)
        self.assertEqual(w.batt_lbl.text(), "L: 80% | R: 90% | Case: 50% (BLE)")
        self.assertEqual(w.device_model_lbl.text(), "Model: AirPods (1st Gen)")
        self.assertEqual(w.mode_lbl.text(), "Mode: Not supported (AirPods (1st Gen))")
        w._shutdown_resources()
        w.deleteLater()


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_quit_on_last = _APP.quitOnLastWindowClosed()
        _APP.setQuitOnLastWindowClosed(False)
        _APP.processEvents()

    def tearDown(self) -> None:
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

        # 2. Unsupported mode/conversation rejected cleanly for AirPods Pro 1 (0x200E)
        stderr = io.StringIO()
        with (
            patch("cli.list_paired_devices", return_value=[("AA:BB:CC:DD:EE:FF", "AirPods Pro 1")]),
            patch("cli.get_device_product_id", return_value=0x200E),
            contextlib.redirect_stderr(stderr),
        ):
            code_mode = cli.run_cli(["mode", "adaptive"])
            code_conv = cli.run_cli(["conversation", "on"])
        self.assertEqual(code_mode, 1)
        self.assertEqual(code_conv, 1)
        self.assertIn("not supported", stderr.getvalue())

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


if __name__ == "__main__":
    unittest.main()
