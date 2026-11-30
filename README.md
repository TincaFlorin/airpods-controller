# AirPods Controller

A lightweight PySide6 (Qt6) desktop utility and CLI for Linux to manage AirPods Noise Control modes and monitor battery and charging status.

## Features

- **Noise Control Modes**: Switch between `Off`, `ANC`, `Transparency`, and `Adaptive` over Bluetooth Classic L2CAP (`0x1001`), plus toggle **Conversation Awareness** (`0x28`).
- **Multi-Generation Support & Capability Gating**: Automatically identifies AirPods 1/2/3/4, AirPods 4 (ANC), AirPods Pro 1/2/3, and AirPods Max (Lightning/USB-C) via BlueZ `Modalias` (with BLE fallback), enabling only the modes, Conversation Awareness, and battery cards (`Left`/`Right`/`Case` vs. single `Headphones`) supported by that generation and current connection state.
- **Battery Cards & Charging Status**: Displays Left, Right, and Case progress bars and battery percentages, highlighting charging components in green with a `⚡` indicator.
- **System Tray & Autostart**: Minimizes to the system tray with quick mode-switching actions, live tooltip summary, and a **Start on login** toggle (`~/.config/autostart/airpods-controller.desktop`).
- **Auto-Pause on Ear Removal**: Detects single-bud and dual-bud in-ear status (`0x06 0x00`) and automatically pauses/resumes active MPRIS2 media players (e.g. Spotify, Firefox) over session D-Bus.
- **Low-Battery Notifications**: Alerts when Left, Right, or Case drops to `≤20%` while discharging.
- **CLI / Shortcut Control**: Run `--mode <off|anc|transparency|adaptive>`, `--cycle-mode`, or `--tray` to control the running instance via local IPC (ideal for desktop global shortcuts).
- **Bluetooth Device Selector & BLE Fallback**: Queries BlueZ D-Bus (`org.bluez`) with `bluetoothctl` fallback, retries L2CAP automatically, caches Case battery, and falls back to Apple BLE Proximity Pairing (`0x004C`) advertisements while disconnected.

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

To remove the desktop entry (and autostart entry) and clean up `airpods_venv`, `__pycache__`, and app data directories:

```bash
./install.sh uninstall
```

## Testing

Run the offline `unittest` suite (covers `protocol`, `bluetooth`, `desktop`, and `main` GUI/IPC/persistence with mocked Bluetooth/D-Bus/`socketpair`, no AirPods hardware required):

```bash
QT_QPA_PLATFORM=offscreen ./airpods_venv/bin/python -m unittest discover -s tests -v
```
