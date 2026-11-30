# AirPods Controller

Control your Apple AirPods on Linux — switch Noise Control modes, check Left, Right, and Case battery levels, and automatically pause media when you take an earbud out.

![AirPods Controller window](screenshots/main.png)

## What It Can Do

- **Noise Control & Conversation Awareness**: Switch between **Off**, **ANC**, **Transparency**, and **Adaptive**, and toggle **Conversation Awareness**.
- **Automatic Model Detection**: Recognizes AirPods 1–4, AirPods 4 (ANC), AirPods Pro 1–3, and AirPods Max, showing only the buttons and battery cards supported by your model.
- **Battery & Charging Status**: Shows Left, Right, and Case battery bars and percentages, highlights charging items in green (`⚡`), and notifies you when battery drops to `20%` or lower.
- **Auto-Pause on Ear Removal**: Pauses music or video players (like Spotify or Firefox) when you remove an earbud and resumes when you put it back in.
- **System Tray, Autostart & Dark Mode**: Minimizes to the system tray for quick mode switching, optionally starts on login, and automatically follows your desktop's dark or light theme.
- **Keyboard Shortcuts & Terminal Control**: Switch or cycle modes from desktop shortcuts or the terminal.

## Requirements

- A Linux desktop (GNOME, KDE, XFCE, etc.) with Bluetooth enabled
- Your AirPods paired in your system's Bluetooth settings

## Installation (Recommended: Flatpak)

### Option 1: Install from the Flatpak Repository (Automatic Updates)

Run these commands once in a terminal:

```bash
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
flatpak remote-add --user --if-not-exists --from airpods-controller https://tincaflorin.github.io/airpods-controller/airpods-controller.flatpakrepo
flatpak install --user airpods-controller io.github.TincaFlorin.airpods-controller
```

After installation, launch **AirPods Controller** from your application menu (or run `flatpak run io.github.TincaFlorin.airpods-controller`).

### Option 2: Download from GitHub Releases

1. Download the `.flatpak` file for your computer (`x86_64` for standard PCs/laptops, or `aarch64` for ARM devices) from the [Releases](https://github.com/TincaFlorin/airpods-controller/releases) page.
2. Open it in your software center, or install it from a terminal:
   ```bash
   flatpak install --user ./airpods-controller-x86_64.flatpak
   ```

> **Note for GNOME users:** GNOME does not show system tray icons by default. The app works normally without a tray icon (closing the window quits the app, and notifications still appear). If you want the tray icon on GNOME, install the **AppIndicator and KStatusNotifierItem Support** extension.

## Keyboard Shortcuts & Terminal Commands

You can bind a desktop shortcut to control a running **AirPods Controller** window:

```bash
# Cycle to the next listening mode
flatpak run io.github.TincaFlorin.airpods-controller --cycle-mode

# Switch directly to a mode (off, anc, transparency, adaptive)
flatpak run io.github.TincaFlorin.airpods-controller --mode anc

# Start minimized in the system tray
flatpak run io.github.TincaFlorin.airpods-controller --tray
```

Or use the standalone terminal command (`airpods-cli`) without opening the window:

```bash
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller devices
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller status
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller mode anc
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller cycle
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller conversation on
flatpak run --command=airpods-cli io.github.TincaFlorin.airpods-controller watch
```

<details>
<summary>CLI options (<code>--mac</code>, <code>--timeout</code>, <code>--json</code>)</summary>

- `-m MAC`, `--mac MAC` — Target a specific Bluetooth MAC address (defaults to your first paired AirPods).
- `-t SECONDS`, `--timeout SECONDS` — Connection/response timeout in seconds (default: `5.0`).
- `--json` — Print machine-readable JSON (or newline-delimited JSON for `watch`).

</details>

---

## Run or Build from Source (Developers)

Requires Python 3, `PySide6`, and BlueZ (`bluetoothctl`).

```bash
python3 -m venv airpods_venv
source airpods_venv/bin/activate
pip install PySide6
python3 main.py
```

### Desktop Launcher Install / Uninstall (Source Install)

```bash
# Install ~/.local/share/applications/airpods-controller.desktop
./install.sh

# Remove the desktop/autostart entries, airpods_venv, __pycache__, and app data
./install.sh uninstall
```

### Build Flatpak Locally

```bash
flatpak-builder --force-clean --user --install build-dir io.github.TincaFlorin.airpods-controller.yml
```

### Run Offline Tests

```bash
QT_QPA_PLATFORM=offscreen ./airpods_venv/bin/python -m unittest discover -s tests -v
```
