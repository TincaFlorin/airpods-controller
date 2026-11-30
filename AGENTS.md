# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project Overview

**AirPods Controller** is a Python / PySide6 (Qt6) desktop utility and CLI for Linux that switches AirPods listening modes (`Off`, `ANC`, `Transparency`, `Adaptive`), toggles Conversation Awareness, auto-pauses/resumes MPRIS2 media on ear removal, sends low-battery notifications, and displays Left, Right, and Case battery/charging status in a window and system tray icon.

## Repository Structure

- `main.py` — GUI (`AirPodsManager`, `_EqualButtonRowLayout`), battery cards, `QSystemTrayIcon`, `QSettings` persistence, low-battery notifications, and `QLocalServer` single-instance/CLI IPC entry point (`--mode`, `--cycle-mode`, `--tray`).
- `cli.py` — Headless CLI (`QCoreApplication`, no `QtWidgets`) supporting `devices`, `status`, `mode`, `cycle`, `conversation`, and `watch` with `--mac`, `--timeout`, and `--json`.
- `bluetooth.py` — BlueZ D-Bus / `bluetoothctl` device discovery and Product ID lookup (`list_paired_devices`, `get_device_product_id`), L2CAP AAP transport (`L2CAPClient`), and BLE battery/model scanning (`BLEBatteryWatcher`).
- `desktop.py` — Linux desktop integrations: MPRIS2 D-Bus auto-pause/resume (`MPRISController`), `notify-send` notification fallback (`send_desktop_notification`), and XDG autostart `.desktop` management (`is_autostart_enabled`, `set_autostart_enabled`).
- `protocol.py` — Pure-Python Apple Accessory Protocol (AAP) and BLE Proximity Pairing constants, AirPods generation capability registry (`AIRPODS_MODELS`, `get_airpods_model`), and packet/Modalias parsers (`parse_ble_battery`, `parse_ble_model_id`, `parse_apple_modalias`, `parse_aap_battery`, `parse_aap_mode`, `parse_aap_ear_detection`, `parse_aap_conversation_awareness`, `ble_nibble_to_entry`).
- `tests/test_app.py` — Offline `unittest` suite covering protocol parsing, generation capability gating, `L2CAPClient` worker/handshake/race guards, `BLEBatteryWatcher`, `MPRISController` (`QDBusVariant` unwrapping), autostart, CLI/IPC, tray minimize/close behavior, battery cards, equal-width mode buttons, preference/mode persistence, and low-battery notifications.
- `install.sh` — Installs/uninstalls `~/.local/share/applications/airpods-controller.desktop` pointing to `airpods_venv/bin/python` and `airpods.svg`.
- `airpods.svg` — Application icon fallback when no system theme icon matches `APP_ID`.
- `README.md` — User-facing setup, CLI flags, usage, and feature documentation.
- `airpods_venv/` — Local Python 3 virtual environment with `PySide6` installed (gitignored).

## Environment & Commands

- **Run the app (GUI)**:
  ```bash
  ./airpods_venv/bin/python main.py
  ```
- **Run the headless CLI**:
  ```bash
  ./airpods_venv/bin/python cli.py status
  ```
- **Run offline tests**:
  ```bash
  QT_QPA_PLATFORM=offscreen ./airpods_venv/bin/python -m unittest discover -s tests -v
  ```
- **Recreate the venv** (if missing):
  ```bash
  python3 -m venv airpods_venv
  ./airpods_venv/bin/pip install PySide6
  ```
- **Syntax / import check**:
  ```bash
  ./airpods_venv/bin/python -m py_compile main.py cli.py bluetooth.py desktop.py protocol.py tests/test_app.py
  ```
- **Desktop entry install / uninstall**:
  ```bash
  ./install.sh
  ./install.sh uninstall   # Note: also removes airpods_venv, __pycache__, autostart entry, and app data dirs
  ```

## Architecture & Protocol Notes

- **Single-instance & CLI IPC (`main.py`)**: `main()` uses `QLocalServer` / `QLocalSocket` (`SocketOption.UserAccessOption`) on `airpods-controller-<uid>` inside `QStandardPaths.StandardLocation.RuntimeLocation` (`XDG_RUNTIME_DIR`). Secondary invocations send `MODE:<name>`, `CYCLE`, or `RAISE`.
- **Device discovery (`bluetooth.py`)**: `list_paired_devices()` queries `org.bluez` (`org.freedesktop.DBus.ObjectManager.GetManagedObjects`) over `QDBusConnection.systemBus()`, falling back to `bluetoothctl devices` if D-Bus fails.
- **L2CAP (Apple Accessory Protocol, PSM `0x1001`, `bluetooth.py` & `protocol.py`)**:
  - `L2CAPClient._connect_worker()` opens a blocking `AF_BLUETOOTH` / `SOCK_SEQPACKET` / `BTPROTO_L2CAP` socket on a daemon thread, switches it to non-blocking, and emits `_socket_ready` / `_connect_failed` with a `_connect_seq` guard back to the Qt UI thread.
  - `_on_connected()` attaches a `QSocketNotifier` (`Read`), notifies `AirPodsManager` (which stops BLE scanning), and runs the AAP initialization handshake: sends `HANDSHAKE_PACKET`, waits for `HANDSHAKE_ACK_HEADER` (`b"\x01\x00\x04\x00"`) to send `SET_FEATURES_PACKET`, and waits for `FEATURES_ACK_HEADER` (`b"\x04\x00\x04\x00\x2b\x00"`) (with a `HANDSHAKE_FALLBACK_MS` timer fallback) to send `NOTIFY_REQ_PACKET`.
  - `_on_data()` handles handshake/feature ACKs and dispatches incoming packets to `parse_aap_battery()`, `parse_aap_mode()`, `parse_aap_ear_detection()` (`EAR_DETECTION_HEADER = b"\x04\x00\x04\x00\x06\x00"`), and `parse_aap_conversation_awareness()` (`CONVERSATION_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x28"`).
  - `MODE_PACKETS` maps `"Off"` (`0x01`), `"ANC"` (`0x02`), `"Transparency"` (`0x03`), and `"Adaptive"` (`0x04`).
  - **Persistence (`main.py`)**: `QSettings("AirPods Controller", "AirPods Controller")` stores listening mode per MAC (`modes/<MAC>`), window geometry (`ui/geometry`), and preference toggles (`prefs/auto_pause`, `prefs/low_battery_alerts`).
- **BLE fallback (`bluetooth.py` & `protocol.py`)**: While L2CAP is disconnected, `BLEBatteryWatcher` uses `QBluetoothDeviceDiscoveryAgent` (`LowEnergyMethod`) to listen for Apple manufacturer data (`0x004C`) starting with `BLE_PROXIMITY_PREFIX` (`b"\x07\x19"`), filtering weak signals below `BLE_MIN_RSSI` (`-75`).
- **Case battery caching (`main.py`)**: Because the charging case has no Bluetooth radio of its own, `_update_battery()` caches the last valid case level in `self._last_case` and displays it as discharging when earbuds are out of the case.

## Conventions & Gotchas

- **PySide6 `Signal(object)` for `int`-keyed dicts**: Never use `Signal(dict)` for pod battery dictionaries (`dict[int, tuple[int, int]]`); Qt's `QVariantMap` conversion rejects non-string keys. Always use `Signal(object)`.
- **PySide6 `QDBusVariant` unwrapping (`desktop.py`)**: `org.freedesktop.DBus.Properties.Get` via `QDBusInterface.call("Get", ...)` returns a `QDBusVariant` wrapper. Always unwrap `val.variant()` when `isinstance(val, QDBusVariant)` before converting to `str`.
- **Qt threading & socket cleanup**: Never block the Qt main thread with `socket.connect()`. When closing the L2CAP socket in `L2CAPClient.cleanup_socket()`, always disable and `deleteLater()` `self.notifier` *before* closing the underlying file descriptor.
- **Equal-dimension mode buttons (`main.py`)**: Listening-mode buttons use `MODE_BUTTON_STYLE` (explicit border/padding/radius on all states so `:checked` does not switch box-model sizing) inside `_EqualButtonRowLayout`, which reserves bold-label width and distributes any pixel remainder into inter-button gaps.
- **Code style**: Follow existing Python 3 type annotations, concise docstrings, and module-level constants for protocol bytes/timings.
