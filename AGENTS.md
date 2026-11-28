# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project Overview

**AirPods KDE Controller** (`AirPods Manager`) is a single-file Python / PySide6 (Qt6) desktop utility for Linux/KDE that switches AirPods listening modes (`ANC`, `Transparency`, `Adaptive`) and displays Left, Right, and Case battery and charging status.

## Repository Structure

- `main.py` — Entire GUI application, Bluetooth L2CAP/BLE protocol handling, BlueZ D-Bus device discovery, and single-instance IPC.
- `install.sh` — Installs/uninstalls `~/.local/share/applications/airpods-manager.desktop` pointing to `airpods_venv/bin/python` and `airpods.svg`.
- `airpods.svg` — Application icon fallback when no system theme icon matches `APP_ID`.
- `README.md` — User-facing setup, usage, and feature documentation.
- `airpods_venv/` — Local Python 3 virtual environment with `PySide6` installed (gitignored).

## Environment & Commands

- **Run the app**:
  ```bash
  ./airpods_venv/bin/python main.py
  ```
- **Recreate the venv** (if missing):
  ```bash
  python3 -m venv airpods_venv
  ./airpods_venv/bin/pip install PySide6
  ```
- **Syntax / import check** (no test suite or linter is currently configured):
  ```bash
  ./airpods_venv/bin/python -m py_compile main.py
  ```
- **Desktop entry install / uninstall**:
  ```bash
  ./install.sh
  ./install.sh uninstall   # Note: also removes airpods_venv, __pycache__, and app data dirs
  ```

## Architecture & Protocol Notes (`main.py`)

- **Single-instance enforcement**: `main()` uses `QLocalServer` / `QLocalSocket` on `airpods-kde-controller-<uid>` inside `QStandardPaths.StandardLocation.RuntimeLocation` (`XDG_RUNTIME_DIR`). Launching a second instance pings the existing server, which raises and activates the existing window.
- **Device discovery**: `_list_paired_devices()` queries `org.bluez` (`org.freedesktop.DBus.ObjectManager.GetManagedObjects`) over `QDBusConnection.systemBus()`, falling back to `bluetoothctl devices` if D-Bus fails.
- **L2CAP (Apple Accessory Protocol, PSM `0x1001`)**:
  - `AirPodsManager._connect_worker()` opens a blocking `AF_BLUETOOTH` / `SOCK_SEQPACKET` / `BTPROTO_L2CAP` socket on a daemon thread, switches it to non-blocking, and emits `connected_signal` / `connect_failed_signal` back to the Qt UI thread.
  - `_on_connected()` attaches a `QSocketNotifier` (`Read`), stops BLE scanning, and runs the AAP initialization handshake: sends `HANDSHAKE`, waits for `HANDSHAKE_ACK_HEADER` (`b"\x01\x00\x04\x00"`) to send `SET_FEATURES`, and waits for `FEATURES_ACK_HEADER` (`b"\x04\x00\x04\x00\x2b\x00"`) (with a `HANDSHAKE_FALLBACK_MS` timer fallback) to send `NOTIFY_REQ`.
  - `on_data()` handles handshake/feature ACKs and dispatches incoming packets to `_parse_aap_battery()` (`BATTERY_PACKET_HEADER = b"\x04\x00\x04\x00\x04\x00"`, 5-byte pod records starting at byte 7; `POD_RIGHT = 2`, `POD_LEFT = 4`, `POD_CASE = 8`) and `_parse_aap_mode()` (`MODE_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x0d"`).
  - `MODES` maps `"ANC"` (`0x02`), `"Transparency"` (`0x03`), and `"Adaptive"` (`0x04`); `"Off"` (`0x01`) is in `MODE_NAMES` but commented out in `MODES`.
  - **Mode persistence**: `QSettings("AirPods KDE Controller", "AirPods Manager")` stores the last active listening mode per device MAC (`modes/<MAC>`) across restarts and disconnects until a live AAP mode notification overrides it.
- **BLE fallback**: While L2CAP is disconnected, `QBluetoothDeviceDiscoveryAgent` (`LowEnergyMethod`) listens for Apple manufacturer data (`0x004C`) starting with `BLE_PROXIMITY_PREFIX` (`b"\x07\x19"`). `_parse_ble_battery()` decodes 10%-step nibbles and charging flags (checking `raw[5] & 0x20 == 0` for left/right nibble swap).
- **Case battery caching**: Because the charging case has no Bluetooth radio of its own, `_update_battery()` caches the last valid case level in `self._last_case` and displays it as discharging when earbuds are out of the case.

## Conventions & Gotchas

- **Qt threading & socket cleanup**: Never block the Qt main thread with `socket.connect()`. When closing the L2CAP socket in `_cleanup_socket()`, always disable and `deleteLater()` `self.notifier` *before* closing the underlying file descriptor.
- **Code style**: Follow existing Python 3 type annotations, concise docstrings, and module-level constants for protocol bytes/timings.
- **Testing changes**: Pure packet-parsing helpers (`_parse_ble_battery`, `_parse_aap_battery`, `_parse_aap_mode`, `_ble_nibble_to_entry`) can be unit-tested offline without Bluetooth hardware.
