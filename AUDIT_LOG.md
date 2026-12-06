# Audit & Patch Log

> Always review this log before making changes so previously fixed bugs and security hardening are preserved.

## 2026-12-06
- **`src/protocol.py`**: Added `VALID_POD_IDS` filtering in `parse_aap_battery()` so unknown/auxiliary pod IDs return `None` instead of blanking valid battery cards.
- **`src/bluetooth.py`**: Filtered `Paired is False` entries in `_fetch_bluez_devices()` (`GetManagedObjects` dict path); added `self._closed or seq != self._connect_seq` check inside `L2CAPClient._connect_worker()` to close superseded/closed sockets immediately; scheduled BLE scan restarts in `BLEBatteryWatcher._on_error()` for transient errors (excluding `UnsupportedPlatformError` / `UnsupportedDiscoveryMethod`).
- **`src/cli.py`**: Bounded `--timeout` with `MAX_TIMEOUT_SEC` (`2_147_483.0` s) in `_parse_timeout()`; routed unsupported-feature early exits in `run_set_mode()`, `run_cycle_mode()`, and `run_conversation()` through `_finish()` to stop timers and close `L2CAPClient`; guarded `run_watch()` socketpair/signal setup with safe conditional cleanup in `finally:`.
- **`src/main.py`**: Tracked authoritative `_conversation_awareness` state so failed sends revert `conv_chk` and `_tray_conv_action`; cleared `_last_ears`, `mpris`, and `_conversation_awareness` in `_reset_battery_state()` and cleared `mpris` when auto-pause is disabled; ignored passive BLE frames/models when no device is selected or when BlueZ-confirmed `product_id` mismatches, and prevented passive BLE (`is_ble=True`) from overwriting `_last_case`.
- **`src/desktop.py` & `install.sh`**: Rejected `\x00` in `_sanitize_desktop_value()`; switched `install.sh` to `set -euo pipefail`, validated `APP_DIR` against quotes/backticks/`$`/`\`/control chars, and changed `$DESKTOP_FILE` permissions from `+x` to `644`.
- **`.github/workflows/flatpak-repo.yml`**: Set `GNUPGHOME` permissions to `0700` with an `EXIT` cleanup trap, validated `KEY_ID` non-empty after GPG import, and replaced `softprops/action-gh-release@v2` with built-in `gh release`.
- **`tests/test_app.py`**: Added regression tests for unknown pod IDs, `GetManagedObjects` `Paired: False` filtering, `BLEBatteryWatcher._on_error()`, superseded `_connect_worker()` sockets, NUL rejection in `_sanitize_desktop_value()`, huge `--timeout` rejection, unsupported CLI resource cleanup, passive BLE spoofing/case protection, and Conversation Awareness revert on send failure (36 tests total passing).

### Reported Errors & Regressions
- **`io.github.TincaFlorin.airpods-controller.yml` (2026-12-06 — GitHub Actions Flatpak Build)**:
  - **Error**: `Failed to download sources: module krb5: Failed to connect to kerberos.org port 443 after 60002 ms: Timeout was reached`.
  - **Fix / Guardrail**: Replaced the single `kerberos.org` source with `https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.3.tar.gz` plus `mirror-urls` fallbacks (`https://deb.debian.org/debian/pool/main/k/krb5/krb5_1.22.3.orig.tar.gz` and `https://kerberos.org/dist/krb5/1.22/krb5-1.22.3.tar.gz`), all pinned to SHA-256 `fe90af8441ad9fa9b064b8e53077cefb782a96f8a68276b031dc54af1789ff0b`.
