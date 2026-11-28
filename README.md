# AirPods KDE Controller

A lightweight PySide6 (Qt6) desktop utility for Linux/KDE to manage AirPods Noise Control modes and monitor battery and charging status.

## Features

- **Noise Control Modes**: Switch between `ANC`, `Transparency`, and `Adaptive` over Bluetooth Classic L2CAP (`0x1001`).
- **Battery & Charging Status**: Displays Left, Right, and Case battery percentages, highlighting charging components in green with a `⚡` indicator.
- **Bluetooth Device Selector**: Lists paired/known Bluetooth devices via `bluetoothctl devices` so you can select your AirPods by name (or enter a MAC address manually).
- **Auto-Connect & BLE Fallback**: Automatically retries L2CAP connection when the case is closed and listens for Apple BLE Proximity Pairing (`0x004C`) advertisements to show 10%-step battery/charging updates while disconnected.
- **Case Battery Caching**: Keeps the last known Case battery percentage visible after both earbuds are removed from the case.

## Requirements

- Linux with BlueZ (`bluetoothctl`)
- Python 3
- `PySide6` (see `requirements.txt`)

## Setup & Usage

```bash
python3 -m venv airpods_venv
source airpods_venv/bin/activate
pip install -r requirements.txt
python3 airpods_manager.py
```

## Desktop Entry Install / Uninstall

To install the `.desktop` launcher into `~/.local/share/applications/airpods-manager.desktop`:

```bash
./install.sh
```

To remove the desktop entry and clean up `airpods_venv`, `__pycache__`, and app data directories:

```bash
./install.sh uninstall
```

## Notes

- The AirPods charging case has no Bluetooth radio of its own; it reports its battery through the earbuds while at least one earbud is in the case, and via BLE advertisements while charging or shortly after opening/closing the lid.
