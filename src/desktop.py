"""Linux desktop integrations: MPRIS2 media control, notifications, and XDG autostart.

System resources managed by this module:
- Session D-Bus (`QDBusConnection.sessionBus()`) for querying and pausing/resuming active
  `org.mpris.MediaPlayer2.*` media players on ear-detection changes.
- `notify-send` subprocess fallback for desktop notifications when no `QSystemTrayIcon`
  is visible.
- XDG autostart `.desktop` entry (`$XDG_CONFIG_HOME/autostart/airpods-controller.desktop`).
"""

import logging
import os
import subprocess
import threading
from pathlib import Path

from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage, QDBusVariant

log = logging.getLogger("airpods.desktop")

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PORTAL_DEST = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_BACKGROUND_IFACE = "org.freedesktop.portal.Background"


def is_flatpak() -> bool:
    """Return True when running inside a Flatpak sandbox."""
    return bool(os.environ.get("FLATPAK_ID")) or Path("/.flatpak-info").is_file()


def autostart_desktop_path() -> Path:
    """Return the XDG autostart desktop entry path for the current user."""
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "autostart" / "airpods-controller.desktop"


def is_autostart_enabled(path: Path | None = None) -> bool:
    """Return True if the autostart `.desktop` entry currently exists."""
    target = path or autostart_desktop_path()
    return target.is_file()


def set_flatpak_autostart_enabled(
    enabled: bool,
    commandline: list[str] | None = None,
    bus: QDBusConnection | None = None,
) -> bool:
    """Request or revoke Flatpak login autostart via `org.freedesktop.portal.Background`."""
    try:
        conn = bus or QDBusConnection.sessionBus()
        if not conn.isConnected():
            log.debug("Background portal skipped: session D-Bus not connected")
            return False
        iface = QDBusInterface(PORTAL_DEST, PORTAL_PATH, PORTAL_BACKGROUND_IFACE, conn)
        reply = iface.call(
            "RequestBackground",
            "",
            {
                "reason": "Start AirPods Controller in the system tray on login",
                "autostart": enabled,
                "background": True,
                "commandline": commandline or ["airpods-controller", "--tray"],
                "dbus-activatable": False,
            },
        )
        ok = reply.type() == QDBusMessage.MessageType.ReplyMessage
        log.debug(
            "Background portal RequestBackground(autostart=%s) -> %s%s",
            enabled,
            ok,
            f" ({reply.errorMessage()})" if not ok else "",
        )
        return ok
    except Exception as exc:
        log.debug("Background portal RequestBackground failed: %s", exc)
        return False


def _sanitize_desktop_value(value: str) -> str:
    """Reject control line breaks and NUL bytes that could corrupt or inject `.desktop` keys."""
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("Desktop entry value must not contain newline or NUL characters")
    return value


def _escape_desktop_exec_arg(arg: str) -> str:
    """Escape a single argument inside a double-quoted Desktop Entry `Exec=` value."""
    _sanitize_desktop_value(arg)
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return escaped.replace("%", "%%")


def set_autostart_enabled(
    enabled: bool,
    python_exe: str,
    script_path: Path,
    icon_path: Path,
    path: Path | None = None,
) -> bool:
    """Create or remove login autostart (via XDG Background Portal in Flatpak, `.desktop` otherwise)."""
    if path is None and is_flatpak():
        return set_flatpak_autostart_enabled(enabled)

    target = path or autostart_desktop_path()
    if not enabled:
        target.unlink(missing_ok=True)
        return True

    target.parent.mkdir(parents=True, exist_ok=True)
    safe_python = _escape_desktop_exec_arg(python_exe)
    safe_script = _escape_desktop_exec_arg(str(script_path))
    safe_workdir = _sanitize_desktop_value(str(script_path.parent))
    safe_icon = _sanitize_desktop_value(str(icon_path))
    content = "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=AirPods Controller",
            "Comment=Control AirPods ANC modes and view battery",
            f'Exec="{safe_python}" "{safe_script}" --tray',
            f"Path={safe_workdir}",
            f"Icon={safe_icon}",
            "Terminal=false",
            "Categories=Utility;AudioVideo;",
            "StartupWMClass=airpods-controller",
            "",
        ]
    )
    target.write_text(content, encoding="utf-8")
    return True


def send_desktop_notification(title: str, body: str, icon_name: str = "audio-headphones") -> bool:
    """Send a desktop notification via `notify-send` as a fallback when tray popups are unavailable."""
    try:
        proc = subprocess.Popen(
            ["notify-send", "-a", "AirPods Controller", "-i", icon_name, "--", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=proc.wait, daemon=True).start()
        return True
    except Exception:
        return False


class MPRISController:
    """Pauses active MPRIS2 media players when an earbud is removed and resumes them when replaced."""

    def __init__(self) -> None:
        self._paused_services: list[str] = []

    @staticmethod
    def _list_mpris_services(bus: QDBusConnection) -> list[str]:
        msg = QDBusMessage.createMethodCall(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "ListNames",
        )
        reply = bus.call(msg)
        if reply.type() != QDBusMessage.MessageType.ReplyMessage or not reply.arguments():
            return []
        names = reply.arguments()[0]
        if not isinstance(names, list):
            return []
        return [str(name) for name in names if str(name).startswith(MPRIS_PREFIX)]

    @staticmethod
    def _playback_status(bus: QDBusConnection, service: str) -> str:
        iface = QDBusInterface(service, MPRIS_PATH, "org.freedesktop.DBus.Properties", bus)
        reply = iface.call("Get", MPRIS_PLAYER_IFACE, "PlaybackStatus")
        if reply.type() == QDBusMessage.MessageType.ReplyMessage and reply.arguments():
            val = reply.arguments()[0]
            if isinstance(val, QDBusVariant):
                val = val.variant()
            return str(val)
        return ""

    @staticmethod
    def _call_player(bus: QDBusConnection, service: str, method: str) -> bool:
        msg = QDBusMessage.createMethodCall(service, MPRIS_PATH, MPRIS_PLAYER_IFACE, method)
        reply = bus.call(msg)
        return reply.type() != QDBusMessage.MessageType.ErrorMessage

    def pause_playing(self) -> list[str]:
        """Pause every currently playing MPRIS2 player and remember it for auto-resume."""
        try:
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected():
                return []
            paused: list[str] = []
            for service in self._list_mpris_services(bus):
                if self._playback_status(bus, service) == "Playing":
                    if self._call_player(bus, service, "Pause"):
                        paused.append(service)
            if paused:
                log.debug("MPRIS paused players: %s", paused)
                for service in paused:
                    if service not in self._paused_services:
                        self._paused_services.append(service)
            return paused
        except Exception as exc:
            log.debug("MPRIS pause_playing error: %s", exc)
            return []

    def resume_paused(self) -> list[str]:
        """Resume only the MPRIS2 players previously paused by `pause_playing()`."""
        if not self._paused_services:
            return []
        resumed: list[str] = []
        try:
            bus = QDBusConnection.sessionBus()
            if bus.isConnected():
                for service in self._paused_services:
                    if self._call_player(bus, service, "Play"):
                        resumed.append(service)
                if resumed:
                    log.debug("MPRIS resumed players: %s", resumed)
        except Exception as exc:
            log.debug("MPRIS resume_paused error: %s", exc)
        self._paused_services.clear()
        return resumed

    def clear(self) -> None:
        """Forget previously paused players (e.g. on disconnect)."""
        self._paused_services.clear()
