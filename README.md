# AirPods KDE Controller

A lightweight PySide6 (Qt6) desktop utility for Linux/KDE to manage AirPods Noise Control modes and monitor battery and charging status.

## Features

- **Noise Control Modes**: Switch between `Off`, `ANC`, `Transparency`, and `Adaptive` over Bluetooth Classic L2CAP (`0x1001`), plus toggle **Conversation Awareness** (`0x28`).
- **Multi-Generation Support & Capability Gating**: Automatically identifies AirPods 1/2/3/4, AirPods 4 (ANC), AirPods Pro 1/2/3, and AirPods Max (Lightning/USB-C) via BlueZ `Modalias` (with BLE fallback), enabling only the modes, Conversation Awareness, and battery cards (`Left`/`Right`/`Case` vs. single `Headphones`) supported by that generation and current connection state.
- **Battery Cards & Charging Status**: Displays Left, Right, and Case progress bars and battery percentages, highlighting charging components in green with a `⚡` indicator.
- **System Tray & Autostart**: Minimizes to the KDE system tray with quick mode-switching actions, live tooltip summary, and a **Start on login** toggle (`~/.config/autostart/airpods-manager.desktop`).
- **Auto-Pause on Ear Removal**: Detects single-bud and dual-bud in-ear status (`0x06 0x00`) and automatically pauses/resumes active MPRIS2 media players (e.g. Spotify, Firefox) over session D-Bus.
- **Low-Battery Notifications**: Alerts when Left, Right, or Case drops to `≤20%` while discharging.
- **CLI / Shortcut Control**: Run `--mode <off|anc|transparency|adaptive>`, `--cycle-mode`, or `--tray` to control the running instance via local IPC (ideal for KDE Global Shortcuts).
- **Bluetooth Device Selector & BLE Fallback**: Queries BlueZ D-Bus (`org.bluez`) with `bluetoothctl` fallback, retries L2CAP automatically, caches Case battery, and falls back to Apple BLE Proximity Pairing (`0x004C`) advertisements while disconnected.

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

CLI options for shortcuts or autostart:

```bash
./airpods_venv/bin/python main.py --tray
./airpods_venv/bin/python main.py --mode anc
./airpods_venv/bin/python main.py --cycle-mode
```

## Desktop Entry Install / Uninstall

To install the `.desktop` launcher into `~/.local/share/applications/airpods-manager.desktop`:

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
