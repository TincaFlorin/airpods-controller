#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$APP_DIR/airpods_venv"
VENV_PY="$VENV_DIR/bin/python"
DESKTOP_DIR="$HOME/.local/share/applications"
DESKTOP_FILE="$DESKTOP_DIR/airpods-controller.desktop"

install_app() {
    if [ ! -x "$VENV_PY" ]; then
        echo "Error: Could not find $VENV_PY" >&2
        exit 1
    fi

    mkdir -p "$DESKTOP_DIR"

    cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=AirPods Controller
Comment=Control AirPods ANC modes and view battery
Exec="$VENV_PY" "$APP_DIR/main.py"
Path=$APP_DIR
Icon=$APP_DIR/airpods.svg
Terminal=false
Categories=Utility;AudioVideo;
StartupWMClass=airpods
EOF

    chmod +x "$DESKTOP_FILE"
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    echo "Installed using $VENV_PY!"
}

uninstall_app() {
    rm -f "$DESKTOP_FILE" "$HOME/.config/autostart/airpods-controller.desktop"
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

    rm -rf "$VENV_DIR" "$APP_DIR/__pycache__"
    rm -rf \
        "$HOME/.config/AirPods Controller" \
        "$HOME/.local/share/AirPods Controller" \
        "$HOME/.cache/AirPods Controller"

    echo "Uninstalled AirPods Controller and cleaned up app data."
}

case "${1:-install}" in
    install)
        install_app
        ;;
    uninstall|--uninstall|-u)
        uninstall_app
        ;;
    -h|--help)
        echo "Usage: $0 [install|uninstall]"
        ;;
    *)
        echo "Unknown option: $1" >&2
        echo "Usage: $0 [install|uninstall]" >&2
        exit 1
        ;;
esac