# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project Overview

**AirPods Controller** is a Python / PySide6 (Qt6) desktop utility and CLI for Linux that switches AirPods listening modes (`Off`, `ANC`, `Transparency`, `Adaptive`), toggles Conversation Awareness, auto-pauses/resumes MPRIS2 media on ear removal, sends low-battery notifications, and displays Left, Right, and Case battery/charging status in a window and system tray icon.

## Repository Structure

- `src/main.py` — GUI (`AirPodsManager`, `_EqualButtonRowLayout`), battery cards, `QSystemTrayIcon`, `QSettings` persistence, low-battery notifications, system color-scheme palette sync (`_install_color_scheme_sync`, `_build_dark_palette`), `APP_ID = "io.github.TincaFlorin.airpods-controller"`, and `QLocalServer` single-instance/CLI IPC entry point (`--mode`, `--cycle-mode`, `--tray`, `--debug`, `--version`).
- `src/cli.py` — Headless CLI (`QCoreApplication`, no `QtWidgets`) supporting `devices`, `status`, `mode`, `cycle`, `conversation`, and `watch` with `--mac`, `--timeout`, `--json`, `--debug`, and `--version`, using `signal.set_wakeup_fd` + `QSocketNotifier` for `SIGINT` handling in `watch`.
- `src/bluetooth.py` — BlueZ D-Bus (`GetManagedObjects` + `Introspect`/`Properties.Get` fallback) / `bluetoothctl` device discovery and Product ID lookup (`list_paired_devices`, `get_device_product_id`), L2CAP AAP transport (`L2CAPClient`), and BLE battery/model scanning (`BLEBatteryWatcher`).
- `src/desktop.py` — Linux desktop integrations: MPRIS2 D-Bus auto-pause/resume (`MPRISController`), `notify-send --` notification fallback with daemon child-reaping (`send_desktop_notification`), Flatpak detection (`is_flatpak`), and login autostart via XDG Background Portal (`set_flatpak_autostart_enabled`) or XDG `.desktop` entry (`is_autostart_enabled`, `set_autostart_enabled`).
- `src/protocol.py` — Shared `APP_VERSION` (`"0.1.2"`), `configure_debug_logging()` (`AIRPODS_DEBUG` / `QT_LOGGING_RULES`), Apple Accessory Protocol (AAP) and BLE Proximity Pairing constants, AirPods generation capability registry (`AIRPODS_MODELS`, `get_airpods_model`), and packet/Modalias parsers (`parse_ble_battery`, `parse_ble_model_id`, `parse_apple_modalias`, `parse_aap_battery`, `parse_aap_mode`, `parse_aap_ear_detection`, `parse_aap_conversation_awareness`, `ble_nibble_to_entry`).
- `tests/test_app.py` — Offline `unittest` suite covering protocol parsing, generation capability gating, BlueZ introspection fallback, `L2CAPClient` worker/handshake/race guards, `BLEBatteryWatcher`, `MPRISController` (`QDBusVariant` unwrapping), autostart, CLI/IPC, tray minimize/close behavior, battery cards, equal-width mode buttons, preference/mode persistence, low-battery notifications, dark-mode palette sync, and Flatpak packaging consistency (`PackagingTests`).
- `install.sh` — Installs/uninstalls `$XDG_DATA_HOME/applications/airpods-controller.desktop` pointing to `airpods_venv/bin/python` and `airpods.svg`.
- `io.github.TincaFlorin.airpods-controller.yml` — Flatpak manifest (`org.freedesktop.Platform` `26.08`, `x86_64` PySide6 wheels, `krb5` with `-std=gnu17` and `WARN_CFLAGS=-Wall`, `PySide6-Essentials==6.12.1` + `PySide6-Addons==6.12.1`).
- `io.github.TincaFlorin.airpods-controller.desktop` & `io.github.TincaFlorin.airpods-controller.metainfo.xml` — Flatpak desktop launcher and AppStream MetaInfo referencing `screenshots/main.png`.
- `.github/workflows/flatpak-repo.yml` — GitHub Actions CI that runs unit tests, builds `x86_64` Flatpak OSTree repo/bundle, optionally GPG-signs commits via `GPG_PRIVATE_KEY`, publishes the repo + `airpods-controller.flatpakrepo` to GitHub Pages, and attaches the `.flatpak` bundle on `v*` tags.
- `airpods.svg` — Application icon fallback when no system theme icon matches `APP_ID`.
- `README.md` — User-facing setup, CLI flags, Flatpak build, usage, and feature documentation.
- `airpods_venv/` — Local Python 3 virtual environment with `PySide6` installed (gitignored).

## Environment & Commands

- **Run the app (GUI)**:
  ```bash
  ./airpods_venv/bin/python src/main.py
  ```
- **Run the headless CLI**:
  ```bash
  ./airpods_venv/bin/python src/cli.py status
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
  ./airpods_venv/bin/python -m py_compile src/main.py src/cli.py src/bluetooth.py src/desktop.py src/protocol.py tests/test_app.py
  ```
- **Desktop entry install / uninstall**:
  ```bash
  ./install.sh
  ./install.sh uninstall   # Removes desktop/autostart entries (including legacy airpods-manager.desktop), airpods_venv, __pycache__, and XDG config/data/cache dirs
  ```
- **Flatpak local build & lint**:
  ```bash
  flatpak-builder --force-clean --user --install build-dir io.github.TincaFlorin.airpods-controller.yml
  flatpak run --command=flatpak-builder-lint org.flatpak.Builder manifest io.github.TincaFlorin.airpods-controller.yml
  ```

## Architecture & Protocol Notes

- **Single-instance & CLI IPC (`src/main.py`)**: `main()` uses `QLocalServer` / `QLocalSocket` (`SocketOption.UserAccessOption`) on `airpods-controller-<uid>` inside `XDG_RUNTIME_DIR` (falling back to a `0o700` cache directory rather than `/tmp`), capping reads to `MAX_IPC_PAYLOAD_BYTES` (4096 bytes) and calling `deleteLater()`. Secondary invocations send `MODE:<name>`, `CYCLE`, or `RAISE`.
- **Empty device list handling (`src/main.py`)**: When `list_paired_devices()` returns `[]`, `refresh_devices()` populates `NO_DEVICE_PLACEHOLDER` with empty `itemData` (`""`) so `_selected_mac()` returns `""` and `connect_pods()` skips connecting rather than falling back to a hardcoded MAC.
- **Theme sync (`src/main.py`)**: `_install_color_scheme_sync()` monitors `QStyleHints.colorScheme()` / `colorSchemeChanged` and applies `_build_dark_palette()` whenever dark mode is requested but the native `QPalette.Window` color is still light (`lightness() >= 128`, e.g., Flatpak `xdgdesktopportal`).
- **Device discovery (`src/bluetooth.py`)**: `list_paired_devices()` queries `org.bluez` (`GetManagedObjects`) over `QDBusConnection.systemBus()`. When `GetManagedObjects` returns an opaque `QDBusArgument`, `_fetch_bluez_devices_via_introspection()` enumerates `/org/bluez/<adapter>/dev_*` via `Introspect` + `Properties.Get` (filtering `Paired is False`), falling back to `bluetoothctl devices` if D-Bus fails.
- **Flatpak permissions (`io.github.TincaFlorin.airpods-controller.yml`)**: Uses `--system-talk-name=org.bluez` (not `--talk-name=org.bluez`, which only applies to session bus) and pairs `--allow=bluetooth` with `--share=network` (without network sharing, `AF_BLUETOOTH` fails with `EAFNOSUPPORT`).
- **L2CAP (Apple Accessory Protocol, PSM `0x1001`, `src/bluetooth.py` & `src/protocol.py`)**:
  - `L2CAPClient._connect_worker()` opens a blocking `AF_BLUETOOTH` / `SOCK_SEQPACKET` / `BTPROTO_L2CAP` socket on a daemon thread, switches it to non-blocking, and emits `_socket_ready` / `_connect_failed` with a `_connect_seq` guard back to the Qt UI thread.
  - `_on_connected()` attaches a `QSocketNotifier` (`Read`), notifies `AirPodsManager` (which stops BLE scanning), and runs the AAP initialization handshake: sends `HANDSHAKE_PACKET`, waits for `HANDSHAKE_ACK_HEADER` (`b"\x01\x00\x04\x00"`) to send `SET_FEATURES_PACKET`, and waits for `FEATURES_ACK_HEADER` (`b"\x04\x00\x04\x00\x2b\x00"`) (with a `HANDSHAKE_FALLBACK_MS` timer fallback) to send `NOTIFY_REQ_PACKET`.
  - `_on_data()` handles handshake/feature ACKs and dispatches incoming packets to `parse_aap_battery()`, `parse_aap_mode()`, `parse_aap_ear_detection()` (`EAR_DETECTION_HEADER = b"\x04\x00\x04\x00\x06\x00"`), and `parse_aap_conversation_awareness()` (`CONVERSATION_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x28"`).
  - `MODE_PACKETS` maps `"Off"` (`0x01`), `"ANC"` (`0x02`), `"Transparency"` (`0x03`), and `"Adaptive"` (`0x04`).
  - **Persistence (`src/main.py`)**: `QSettings("AirPods Controller", "AirPods Controller")` stores listening mode per MAC (`modes/<MAC>`), window geometry (`ui/geometry`), and preference toggles (`prefs/auto_pause`, `prefs/low_battery_alerts`, and `prefs/autostart` inside Flatpak where host `~/.config/autostart` is not readable).
- **BLE fallback (`src/bluetooth.py` & `src/protocol.py`)**: While L2CAP is disconnected, `BLEBatteryWatcher` uses `QBluetoothDeviceDiscoveryAgent` (`LowEnergyMethod`) to listen for Apple manufacturer data (`0x004C`) starting with `BLE_PROXIMITY_PREFIX` (`b"\x07\x19"`), filtering unknown (`0`) or weak RSSI signals below `BLE_MIN_RSSI` (`-75`).
- **Case battery caching (`src/main.py`)**: Because the charging case has no Bluetooth radio of its own, `_update_battery()` caches the last valid case level in `self._last_case` and displays it as discharging when earbuds are out of the case.

## Conventions & Gotchas

- **PySide6 `Signal(object)` for `int`-keyed dicts**: Never use `Signal(dict)` for pod battery dictionaries (`dict[int, tuple[int, int]]`); Qt's `QVariantMap` conversion rejects non-string keys. Always use `Signal(object)`.
- **PySide6 `QDBusVariant` & `QDBusArgument` (`src/desktop.py`, `src/bluetooth.py`)**: `org.freedesktop.DBus.Properties.Get` via `QDBusInterface.call("Get", ...)` returns a `QDBusVariant` wrapper—always unwrap `val.variant()` when `isinstance(val, QDBusVariant)` before converting. In PySide6 `6.12+`, `GetManagedObjects` and `GetAll` return an opaque `QDBusArgument` (`beginMapEntry()` errors as read-only), so BlueZ enumeration must keep the `Introspect` + `Properties.Get` path alongside the `dict` fast path used by unit tests.
- **Qt threading & socket cleanup**: Never block the Qt main thread with `socket.connect()`. When closing the L2CAP socket in `L2CAPClient.cleanup_socket()`, always disable and `deleteLater()` `self.notifier` *before* closing the underlying file descriptor.
- **Equal-dimension mode buttons (`src/main.py`)**: Listening-mode buttons use `MODE_BUTTON_STYLE` (explicit border/padding/radius on all states so `:checked` does not switch box-model sizing) inside `_EqualButtonRowLayout`, which reserves bold-label width and distributes any pixel remainder into inter-button gaps.
- **Code style**: Follow existing Python 3 type annotations, concise docstrings, and module-level constants for protocol bytes/timings.

## Audit & Patch Log

### 2026-12-06
- **`src/protocol.py`**: Added `VALID_POD_IDS` filtering in `parse_aap_battery()` so unknown/auxiliary pod IDs return `None` instead of blanking valid battery cards.
- **`src/bluetooth.py`**: Filtered `Paired is False` entries in `_fetch_bluez_devices()` (`GetManagedObjects` dict path); added `self._closed or seq != self._connect_seq` check inside `L2CAPClient._connect_worker()` to close superseded/closed sockets immediately; scheduled BLE scan restarts in `BLEBatteryWatcher._on_error()` for transient errors (excluding `UnsupportedPlatformError` / `UnsupportedDiscoveryMethod`).
- **`src/cli.py`**: Bounded `--timeout` with `MAX_TIMEOUT_SEC` (`2_147_483.0` s) in `_parse_timeout()`; routed unsupported-feature early exits in `run_set_mode()`, `run_cycle_mode()`, and `run_conversation()` through `_finish()` to stop timers and close `L2CAPClient`; guarded `run_watch()` socketpair/signal setup with safe conditional cleanup in `finally:`.
- **`src/main.py`**: Tracked authoritative `_conversation_awareness` state so failed sends revert `conv_chk` and `_tray_conv_action`; cleared `_last_ears`, `mpris`, and `_conversation_awareness` in `_reset_battery_state()` and cleared `mpris` when auto-pause is disabled; ignored passive BLE frames/models when no device is selected or when BlueZ-confirmed `product_id` mismatches, and prevented passive BLE (`is_ble=True`) from overwriting `_last_case`.
- **`src/desktop.py` & `install.sh`**: Rejected `\x00` in `_sanitize_desktop_value()`; switched `install.sh` to `set -euo pipefail`, validated `APP_DIR` against quotes/backticks/`$`/`\`/control chars, and changed `$DESKTOP_FILE` permissions from `+x` to `644`.
- **`.github/workflows/flatpak-repo.yml`**: Set `GNUPGHOME` permissions to `0700` with an `EXIT` cleanup trap, validated `KEY_ID` non-empty after GPG import, and replaced `softprops/action-gh-release@v2` with built-in `gh release`.
- **`tests/test_app.py`**: Added regression tests for unknown pod IDs, `GetManagedObjects` `Paired: False` filtering, `BLEBatteryWatcher._on_error()`, superseded `_connect_worker()` sockets, NUL rejection in `_sanitize_desktop_value()`, huge `--timeout` rejection, unsupported CLI resource cleanup, passive BLE spoofing/case protection, and Conversation Awareness revert on send failure (36 tests total passing).
