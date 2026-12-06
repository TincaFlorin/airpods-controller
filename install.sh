#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$APP_DIR/airpods_venv"
VENV_PY="$VENV_DIR/bin/python"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
DESKTOP_DIR="$DATA_HOME/applications"
DESKTOP_FILE="$DESKTOP_DIR/airpods-controller.desktop"

install_app() {
    if [ ! -x "$VENV_PY" ]; then
        echo "Error: Could not find $VENV_PY" >&2
        exit 1
    fi

    if [[ "$APP_DIR" =~ [\"\`\$\\[:cntrl:]] ]]; then
        echo "Error: Repository path contains unsafe characters for a .desktop Exec entry: $APP_DIR" >&2
        exit 1
    fi

    mkdir -p "$DESKTOP_DIR"

    exec_venv="${VENV_PY//%/%%}"
    exec_main="${APP_DIR//%/%%}/src/main.py"

    cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=AirPods Controller
Comment=Control AirPods ANC modes and view battery
Exec="$exec_venv" "$exec_main"
Path=$APP_DIR
Icon=$APP_DIR/airpods.svg
Terminal=false
Categories=Utility;AudioVideo;
StartupWMClass=io.github.TincaFlorin.airpods-controller
EOF

    chmod 644 "$DESKTOP_FILE"
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    echo "Installed using $VENV_PY!"
}

uninstall_app() {
    rm -f \
        "$DESKTOP_FILE" \
        "$DESKTOP_DIR/airpods-manager.desktop" \
        "$CONFIG_HOME/autostart/airpods-controller.desktop" \
        "$CONFIG_HOME/autostart/airpods-manager.desktop"
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

    rm -rf "$VENV_DIR" "$APP_DIR/__pycache__" "$APP_DIR/src/__pycache__"
    rm -rf \
        "$CONFIG_HOME/AirPods Controller" \
        "$DATA_HOME/AirPods Controller" \
        "$CACHE_HOME/AirPods Controller"

    echo "Uninstalled AirPods Controller and removed desktop entry and app data."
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