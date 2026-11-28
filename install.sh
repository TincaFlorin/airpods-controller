#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$APP_DIR/airpods_venv/bin/python"

if [ ! -x "$VENV_PY" ]; then
    echo "Error: Could not find $VENV_PY" >&2
    exit 1
fi

DESKTOP_FILE="$HOME/.local/share/applications/airpods-manager.desktop"
mkdir -p "$HOME/.local/share/applications"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=AirPods Manager
Comment=Control AirPods ANC modes and view battery
Exec="$VENV_PY" "$APP_DIR/airpods_manager.py"
Path=$APP_DIR
Icon=$APP_DIR/airpods.svg
Terminal=false
Categories=Utility;AudioVideo;
StartupWMClass=airpods
EOF

chmod +x "$DESKTOP_FILE"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed using $VENV_PY!"