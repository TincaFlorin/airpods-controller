# AirPods Controller

A lightweight PySide6 (Qt6) desktop utility and CLI for Linux to manage AirPods Noise Control modes and monitor battery and charging status.

## Features

- **Noise Control Modes**: Switch between `Off`, `ANC`, `Transparency`, and `Adaptive` over Bluetooth Classic L2CAP (`0x1001`), plus toggle **Conversation Awareness** (`0x28`).
- **Multi-Generation Support & Capability Gating**: Automatically identifies AirPods 1/2/3/4, AirPods 4 (ANC), AirPods Pro 1/2/3, and AirPods Max (Lightning/USB-C) via BlueZ `Modalias` (with BLE fallback), enabling only the modes, Conversation Awareness, and battery cards (`Left`/`Right`/`Case` vs. single `Headphones`) supported by that generation and current connection state.
- **Battery Cards & Charging Status**: Displays Left, Right, and Case progress bars and battery percentages, highlighting charging components in green with a `⚡` indicator.
- **System Tray, Autostart & Theme Sync**: Minimizes to the system tray with quick mode-switching actions, live tooltip summary, a **Start on login** toggle (`~/.config/autostart/airpods-controller.desktop`), and automatic system dark/light palette synchronization via `QStyleHints.colorScheme()`.
- **Auto-Pause on Ear Removal**: Detects single-bud and dual-bud in-ear status (`0x06 0x00`) and automatically pauses/resumes active MPRIS2 media players (e.g. Spotify, Firefox) over session D-Bus.
- **Low-Battery Notifications**: Alerts when Left, Right, or Case drops to `≤20%` while discharging.
- **CLI / Shortcut Control**: Run `--mode <off|anc|transparency|adaptive>`, `--cycle-mode`, or `--tray` to control the running instance via local IPC (ideal for desktop global shortcuts).
- **Bluetooth Device Selector & BLE Fallback**: Queries BlueZ D-Bus (`org.bluez` via `GetManagedObjects` with `Introspect` + `Properties.Get` and `bluetoothctl` fallbacks), retries L2CAP automatically, caches Case battery, and falls back to Apple BLE Proximity Pairing (`0x004C`) advertisements while disconnected.
- **GUI & Headless CLI**: Run `main.py` for the desktop/tray UI (with `--mode`, `--cycle-mode`, `--tray` IPC flags), or run `cli.py` in headless terminals, SSH sessions, and scripts with human-readable or `--json` output.

## Requirements

- Linux with BlueZ (`bluetoothctl`)
- Python 3
- `PySide6`

## Setup & Usage

```bash
python3 -m venv airpods_venv
source airpods_venv/bin/activate
pip install PySide6
python3 main.py
```

### Desktop GUI (`main.py`)

CLI options for shortcuts or autostart (forwarded to the running GUI instance via local IPC):

```bash
./airpods_venv/bin/python main.py --tray
./airpods_venv/bin/python main.py --mode anc
./airpods_venv/bin/python main.py --cycle-mode
```

### Headless CLI (`cli.py`)

`cli.py` runs without a display server (`QCoreApplication`) and connects directly over Bluetooth L2CAP (`0x1001`).

```bash
# List paired Bluetooth devices and detected AirPods models
./airpods_venv/bin/python cli.py devices

# Show battery levels, listening mode, ear detection, and Conversation Awareness
./airpods_venv/bin/python cli.py status
./airpods_venv/bin/python cli.py --json status

# Switch or cycle listening mode
./airpods_venv/bin/python cli.py mode anc
./airpods_venv/bin/python cli.py cycle

# Toggle Conversation Awareness (AirPods Pro 2/3 & AirPods 4 ANC)
./airpods_venv/bin/python cli.py conversation on

# Stream live battery/mode/sensor events (Ctrl+C to stop)
./airpods_venv/bin/python cli.py watch
./airpods_venv/bin/python cli.py --json watch
```

Global CLI flags:
- `-m MAC`, `--mac MAC` — Target a specific Bluetooth MAC address (defaults to the first paired AirPods device).
- `-t SECONDS`, `--timeout SECONDS` — Connection/response timeout in seconds (default: `5.0`).
- `--json` — Emit JSON (or newline-delimited JSON for `watch`).

## Desktop Entry Install / Uninstall

To install the `.desktop` launcher into `~/.local/share/applications/airpods-controller.desktop`:

```bash
./install.sh
```

To remove the `.desktop` launcher (including any legacy `airpods-manager.desktop` entry), autostart entry, `airpods_venv`, `__pycache__`, and app data directories:

```bash
./install.sh uninstall
```

## Flatpak Repository & Build

### Install from GitHub Pages Flatpak Repo

Once GitHub Pages is enabled (**Settings → Pages → Source: GitHub Actions**), `.github/workflows/flatpak-repo.yml` publishes `x86_64` and `aarch64` builds to `https://tincaflorin.github.io/airpods-controller/`:

```bash
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
# If repository secret GPG_PRIVATE_KEY is configured:
flatpak remote-add --user --if-not-exists --from airpods-controller https://tincaflorin.github.io/airpods-controller/airpods-controller.flatpakrepo
# Or without GPG signing:
flatpak remote-add --user --if-not-exists --no-gpg-verify airpods-controller https://tincaflorin.github.io/airpods-controller/
flatpak install --user airpods-controller io.github.TincaFlorin.airpods-controller
```

On `v*` tag pushes, the workflow also attaches `airpods-controller-x86_64.flatpak` and `airpods-controller-aarch64.flatpak` bundles to the GitHub Release.

### Build Locally from Source

Build and install locally with `flatpak-builder` (`org.freedesktop.Platform` `26.08` for `x86_64` and `aarch64`):

```bash
flatpak-builder --force-clean --user --install build-dir io.github.TincaFlorin.airpods-controller.yml
flatpak run io.github.TincaFlorin.airpods-controller
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller status
```

## Testing

Run the offline `unittest` suite (covers `protocol`, `bluetooth`, `desktop`, `main` GUI/IPC/persistence/theme sync, `cli`, and Flatpak metadata with mocked Bluetooth/D-Bus/`socketpair`, no AirPods hardware required):

```bash
QT_QPA_PLATFORM=offscreen ./airpods_venv/bin/python -m unittest discover -s tests -v
```
