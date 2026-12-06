#!/usr/bin/env python3
"""AirPods Controller — Headless CLI for status, mode switching, and live monitoring.

Uses `QCoreApplication` (no QtWidgets/display server required) with `bluetooth.py` and
`protocol.py` to query paired AirPods, read battery/mode/ear/conversation state over
Bluetooth Classic L2CAP (AAP PSM `0x1001`), and switch listening modes from a terminal
or script.
"""

import argparse
import json
import logging
import math
import re
import signal
import socket
import sys
from typing import Any

from PySide6.QtCore import QCoreApplication, QLoggingCategory, QSocketNotifier, QTimer

from bluetooth import L2CAPClient, get_device_product_id, list_paired_devices
from protocol import (
    APP_VERSION,
    CONVERSATION_PACKETS,
    EAR_IN_CASE,
    EAR_IN_EAR,
    EAR_OUT_OF_EAR,
    MODE_PACKETS,
    POD_CASE,
    POD_LEFT,
    POD_RIGHT,
    POD_SINGLE,
    QT_DEBUG_RULES,
    STATUS_CHARGING,
    STATUS_DISCHARGING,
    STATUS_DISCONNECTED,
    AirPodsModel,
    configure_debug_logging,
    get_airpods_model,
)

log = logging.getLogger("airpods.cli")

DEFAULT_TIMEOUT_SEC = 5.0
MAX_TIMEOUT_SEC = 2_147_483.0
HANDSHAKE_SETTLE_MS = 450
STATUS_SETTLE_MS = 350
POST_SEND_WAIT_MS = 200

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")
MODE_ORDER = list(MODE_PACKETS.keys())
MODE_LOOKUP = {name.lower(): name for name in MODE_ORDER}

EAR_STATE_LABELS = {
    EAR_IN_EAR: "in_ear",
    EAR_OUT_OF_EAR: "out_of_ear",
    EAR_IN_CASE: "in_case",
}

POD_KEY_NAMES = {
    POD_SINGLE: "headphones",
    POD_LEFT: "left",
    POD_RIGHT: "right",
    POD_CASE: "case",
}

POD_DISPLAY_NAMES = {
    POD_SINGLE: "Headphones",
    POD_LEFT: "Left",
    POD_RIGHT: "Right",
    POD_CASE: "Case",
}


def _format_battery_entry(entry: tuple[int, int]) -> dict[str, Any]:
    """Convert a `(level, status)` tuple into a structured dict for CLI/JSON output."""
    level, status = entry
    if status == STATUS_DISCONNECTED or level > 100:
        return {"level": None, "status": "disconnected", "charging": False}
    charging = status == STATUS_CHARGING
    return {
        "level": level,
        "status": "charging" if charging else "discharging",
        "charging": charging,
    }


def _format_battery_text(entry: tuple[int, int]) -> str:
    """Format a `(level, status)` tuple as a human-readable string."""
    info = _format_battery_entry(entry)
    if info["status"] == "disconnected":
        return "Disconnected"
    suffix = " (charging)" if info["charging"] else ""
    return f"{info['level']}%{suffix}"


def _format_ear_state(state: int) -> str:
    return EAR_STATE_LABELS.get(state, f"unknown({state})")


def resolve_target_device(
    mac: str | None,
    devices: list[tuple[str, str]] | None = None,
) -> tuple[str, str] | None:
    """Resolve `(mac, name)` from an explicit MAC or by picking the first paired AirPods."""
    paired = list_paired_devices() if devices is None else devices
    if mac:
        if not MAC_RE.fullmatch(mac.strip()):
            return None
        target = mac.strip().upper()
        for dev_mac, dev_name in paired:
            if dev_mac.upper() == target:
                return (dev_mac, dev_name)
        return (target, target)

    for dev_mac, dev_name in paired:
        if "airpods" in dev_name.lower():
            return (dev_mac, dev_name)
    return paired[0] if paired else None


class _CLISession:
    """Drives a single headless L2CAP session inside `QCoreApplication`."""

    def __init__(
        self,
        app: QCoreApplication,
        client: L2CAPClient,
        mac: str,
        name: str,
        model: AirPodsModel,
        timeout_sec: float,
        as_json: bool,
    ) -> None:
        self.app = app
        self.client = client
        self.mac = mac
        self.name = name
        self.model = model
        self.as_json = as_json

        self.exit_code = 0
        self.error_message: str | None = None
        self.battery: dict[int, tuple[int, int]] | None = None
        self.mode: str | None = None
        self.ears: tuple[int, int] | None = None
        self.conversation_awareness: bool | None = None
        self._done = False
        self._timers: list[QTimer] = []

        self._timeout_timer = self._new_timer(self._on_timeout)
        if timeout_sec > 0:
            self._timeout_timer.start(int(timeout_sec * 1000))

        self.client.disconnected.connect(self._on_disconnected)
        self.client.status_changed.connect(self._on_status)

    def _new_timer(self, callback) -> QTimer:
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        self._timers.append(timer)
        return timer

    def _finish(self, code: int, error: str | None = None) -> None:
        if self._done:
            return
        self._done = True
        for timer in self._timers:
            timer.stop()
        self.exit_code = code
        self.error_message = error
        self.client.close()
        self.app.quit()

    def _on_timeout(self) -> None:
        self._finish(1, f"Timed out waiting for AirPods ({self.mac}).")

    def _on_status(self, msg: str) -> None:
        if not self.client.is_connected() and "Waiting for AirPods" in msg:
            self._finish(1, msg)

    def _on_disconnected(self) -> None:
        if not self._done:
            self._finish(1, f"Disconnected from AirPods ({self.mac}).")

    def run_status(self) -> int:
        settle_timer = self._new_timer(self._emit_status_and_exit)

        def on_battery(pods: dict[int, tuple[int, int]]) -> None:
            self.battery = pods
            if not settle_timer.isActive():
                settle_timer.start(STATUS_SETTLE_MS)

        def on_mode(mode: str) -> None:
            self.mode = mode

        def on_ears(ears: tuple[int, int]) -> None:
            self.ears = ears

        def on_conv(enabled: bool) -> None:
            self.conversation_awareness = enabled

        self.client.battery_received.connect(on_battery)
        self.client.mode_received.connect(on_mode)
        self.client.ear_detection_received.connect(on_ears)
        self.client.conversation_awareness_received.connect(on_conv)
        self.client.connect_to(self.mac)
        self.app.exec()
        return self.exit_code

    def _emit_status_and_exit(self) -> None:
        payload: dict[str, Any] = {
            "mac": self.mac,
            "name": self.name,
            "model": self.model.name,
            "mode": self.mode,
            "battery": {
                POD_KEY_NAMES.get(pid, str(pid)): _format_battery_entry(entry)
                for pid, entry in (self.battery or {}).items()
            },
            "ear_detection": (
                {
                    "primary": _format_ear_state(self.ears[0]),
                    "secondary": _format_ear_state(self.ears[1]),
                }
                if self.ears is not None
                else None
            ),
            "conversation_awareness": self.conversation_awareness,
        }
        if self.as_json:
            print(json.dumps(payload))
        else:
            print(f"Device: {self.name} ({self.mac})")
            print(f"Model: {self.model.name}")
            print(f"Mode: {self.mode or 'Unknown'}")
            if self.battery:
                parts = [
                    f"{POD_DISPLAY_NAMES.get(pid, str(pid))}: {_format_battery_text(entry)}"
                    for pid, entry in self.battery.items()
                ]
                print(f"Battery: {' | '.join(parts)}")
            else:
                print("Battery: Unknown")
            if self.ears is not None:
                print(
                    f"Ears: primary={_format_ear_state(self.ears[0])}, "
                    f"secondary={_format_ear_state(self.ears[1])}"
                )
            if self.conversation_awareness is not None:
                state = "On" if self.conversation_awareness else "Off"
                print(f"Conversation Awareness: {state}")
        self._finish(0)

    def run_set_mode(self, target_mode: str) -> int:
        if target_mode not in self.model.supported_modes:
            self._finish(1, f"Mode '{target_mode}' is not supported on {self.model.name}.")
            return self.exit_code

        send_timer = self._new_timer(lambda: None)
        done_timer = self._new_timer(lambda: None)
        sent = False

        def send_now() -> None:
            nonlocal sent
            if sent or self._done:
                return
            sent = True
            if self.client.send_packet(MODE_PACKETS[target_mode]):
                self.mode = target_mode
                done_timer.start(POST_SEND_WAIT_MS)
            else:
                self._finish(1, f"Failed to send mode '{target_mode}' to {self.mac}.")

        def finish_ok() -> None:
            if self.as_json:
                print(json.dumps({"mac": self.mac, "model": self.model.name, "mode": self.mode}))
            else:
                print(f"Mode set to {self.mode} ({self.name}).")
            self._finish(0)

        def on_connected() -> None:
            send_timer.start(HANDSHAKE_SETTLE_MS)

        def on_mode_echo(mode: str) -> None:
            if sent and mode == target_mode:
                self.mode = mode
                done_timer.stop()
                finish_ok()

        done_timer.timeout.connect(finish_ok)
        send_timer.timeout.connect(send_now)
        self.client.connected.connect(on_connected)
        self.client.mode_received.connect(on_mode_echo)
        self.client.connect_to(self.mac)
        self.app.exec()
        return self.exit_code

    def run_cycle_mode(self) -> int:
        supported = [m for m in MODE_ORDER if m in self.model.supported_modes]
        if not supported:
            self._finish(1, f"Listening modes are not supported on {self.model.name}.")
            return self.exit_code

        send_timer = self._new_timer(lambda: None)
        done_timer = self._new_timer(lambda: None)
        sent = False
        target_mode: str | None = None

        def send_next() -> None:
            nonlocal sent, target_mode
            if sent or self._done:
                return
            sent = True
            if self.mode in supported:
                next_idx = (supported.index(self.mode) + 1) % len(supported)
            else:
                next_idx = 0
            target_mode = supported[next_idx]
            if self.client.send_packet(MODE_PACKETS[target_mode]):
                done_timer.start(POST_SEND_WAIT_MS)
            else:
                self._finish(1, f"Failed to send mode '{target_mode}' to {self.mac}.")

        def finish_ok() -> None:
            if self.as_json:
                print(json.dumps({"mac": self.mac, "model": self.model.name, "mode": target_mode}))
            else:
                print(f"Mode set to {target_mode} ({self.name}).")
            self._finish(0)

        def on_mode(mode: str) -> None:
            if not sent:
                self.mode = mode
                send_timer.stop()
                send_next()
            elif mode == target_mode:
                done_timer.stop()
                finish_ok()

        def on_connected() -> None:
            send_timer.start(HANDSHAKE_SETTLE_MS + STATUS_SETTLE_MS)

        done_timer.timeout.connect(finish_ok)
        send_timer.timeout.connect(send_next)
        self.client.connected.connect(on_connected)
        self.client.mode_received.connect(on_mode)
        self.client.connect_to(self.mac)
        self.app.exec()
        return self.exit_code

    def run_conversation(self, enabled: bool) -> int:
        if not self.model.supports_conversation_awareness:
            self._finish(1, f"Conversation Awareness is not supported on {self.model.name}.")
            return self.exit_code

        send_timer = self._new_timer(lambda: None)
        done_timer = self._new_timer(lambda: None)
        sent = False

        def send_now() -> None:
            nonlocal sent
            if sent or self._done:
                return
            sent = True
            if self.client.send_packet(CONVERSATION_PACKETS[enabled]):
                done_timer.start(POST_SEND_WAIT_MS)
            else:
                self._finish(1, f"Failed to update Conversation Awareness on {self.mac}.")

        def finish_ok() -> None:
            if self.as_json:
                print(
                    json.dumps(
                        {
                            "mac": self.mac,
                            "model": self.model.name,
                            "conversation_awareness": enabled,
                        }
                    )
                )
            else:
                state = "On" if enabled else "Off"
                print(f"Conversation Awareness set to {state} ({self.name}).")
            self._finish(0)

        def on_connected() -> None:
            send_timer.start(HANDSHAKE_SETTLE_MS)

        done_timer.timeout.connect(finish_ok)
        send_timer.timeout.connect(send_now)
        self.client.connected.connect(on_connected)
        self.client.connect_to(self.mac)
        self.app.exec()
        return self.exit_code

    def run_watch(self) -> int:
        self._timeout_timer.stop()

        def emit_event(event: str, data: Any) -> None:
            if self.as_json:
                print(json.dumps({"event": event, "data": data}), flush=True)
            else:
                print(f"[{event}] {data}", flush=True)

        def on_connected() -> None:
            emit_event("connected", {"mac": self.mac, "model": self.model.name})

        def on_battery(pods: dict[int, tuple[int, int]]) -> None:
            if self.as_json:
                data = {
                    POD_KEY_NAMES.get(pid, str(pid)): _format_battery_entry(entry)
                    for pid, entry in pods.items()
                }
            else:
                data = " | ".join(
                    f"{POD_DISPLAY_NAMES.get(pid, str(pid))}: {_format_battery_text(entry)}"
                    for pid, entry in pods.items()
                )
            emit_event("battery", data)

        def on_mode(mode: str) -> None:
            emit_event("mode", mode)

        def on_ears(ears: tuple[int, int]) -> None:
            data = {
                "primary": _format_ear_state(ears[0]),
                "secondary": _format_ear_state(ears[1]),
            }
            emit_event("ear_detection", data if self.as_json else f"{data['primary']}, {data['secondary']}")

        def on_conv(enabled: bool) -> None:
            emit_event("conversation_awareness", enabled if self.as_json else ("On" if enabled else "Off"))

        sig_read = None
        sig_write = None
        sig_notifier = None
        prev_sigint = None
        prev_wakeup_fd = None

        def on_sigint() -> None:
            try:
                if sig_read is not None:
                    sig_read.recv(64)
            except OSError:
                pass
            self._finish(0)

        try:
            sig_read, sig_write = socket.socketpair()
            sig_read.setblocking(False)
            sig_write.setblocking(False)
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_wakeup_fd = signal.set_wakeup_fd(sig_write.fileno(), warn_on_full_buffer=False)
            signal.signal(signal.SIGINT, lambda *_: None)
            sig_notifier = QSocketNotifier(sig_read.fileno(), QSocketNotifier.Type.Read)
            sig_notifier.activated.connect(on_sigint)
            self.client.connected.connect(on_connected)
            self.client.battery_received.connect(on_battery)
            self.client.mode_received.connect(on_mode)
            self.client.ear_detection_received.connect(on_ears)
            self.client.conversation_awareness_received.connect(on_conv)
            self.client.connect_to(self.mac)
            self.app.exec()
        finally:
            if sig_notifier is not None:
                sig_notifier.setEnabled(False)
                sig_notifier.deleteLater()
            if prev_wakeup_fd is not None:
                signal.set_wakeup_fd(prev_wakeup_fd)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if sig_read is not None:
                sig_read.close()
            if sig_write is not None:
                sig_write.close()
        return self.exit_code


def _parse_timeout(raw: str) -> float:
    """Validate `--timeout` as a finite non-negative number of seconds."""
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timeout value: {raw!r}") from exc
    if not math.isfinite(val) or val < 0 or val > MAX_TIMEOUT_SEC:
        raise argparse.ArgumentTypeError(
            f"timeout must be a finite number between 0 and {int(MAX_TIMEOUT_SEC)}, got {raw!r}"
        )
    return val


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="Headless CLI for AirPods Controller (status, modes, and monitoring).",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"AirPods Controller {APP_VERSION}",
    )
    parser.add_argument(
        "-m",
        "--mac",
        help="Target Bluetooth MAC address (defaults to the first paired AirPods device)",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=_parse_timeout,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Connection timeout in seconds (default: {DEFAULT_TIMEOUT_SEC})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output JSON (or newline-delimited JSON for 'watch')",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Enable verbose debug logging to stderr (Bluetooth, D-Bus, and Qt logs)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("devices", help="List paired Bluetooth devices and detected AirPods models")
    sub.add_parser("status", help="Show battery, listening mode, ear detection, and model info")

    mode_p = sub.add_parser("mode", help="Switch listening mode")
    mode_p.add_argument("value", choices=list(MODE_LOOKUP.keys()), type=str.lower)

    sub.add_parser("cycle", help="Cycle to the next supported listening mode")

    conv_p = sub.add_parser("conversation", help="Enable or disable Conversation Awareness")
    conv_p.add_argument("state", choices=["on", "off"], type=str.lower)

    sub.add_parser("watch", help="Stream live battery, mode, and sensor events until Ctrl+C")
    return parser


def _cmd_devices(as_json: bool) -> int:
    devices = list_paired_devices()
    entries = []
    for mac, name in devices:
        pid = get_device_product_id(mac)
        model = get_airpods_model(pid)
        entries.append(
            {
                "mac": mac,
                "name": name,
                "product_id": f"0x{pid:04X}" if pid is not None else None,
                "model": model.name if pid is not None else None,
            }
        )
    if as_json:
        print(json.dumps(entries))
    elif not entries:
        print("No paired Bluetooth devices found.")
    else:
        for item in entries:
            model_suffix = f" [{item['model']}]" if item["model"] else ""
            print(f"{item['mac']}  {item['name']}{model_suffix}")
    return 0


def run_cli(
    argv: list[str] | None = None,
    client_factory=L2CAPClient,
) -> int:
    """Execute the headless CLI with `argv` and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    debug_enabled = configure_debug_logging(args.debug)

    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication(sys.argv[:1])
    if debug_enabled:
        QLoggingCategory.setFilterRules(QT_DEBUG_RULES)
        log.debug("CLI command=%s mac=%s timeout=%.2fs", args.command, args.mac or "auto", args.timeout)

    if args.command == "devices":
        return _cmd_devices(args.json)

    resolved = resolve_target_device(args.mac)
    if resolved is None:
        msg = (
            f"Invalid Bluetooth MAC address: {args.mac}"
            if args.mac
            else "No paired Bluetooth devices found. Pass --mac <MAC> explicitly."
        )
        print(msg, file=sys.stderr)
        return 1

    mac, name = resolved
    model = get_airpods_model(get_device_product_id(mac))
    log.debug("CLI target mac=%s name=%r model=%s", mac, name, model.name)
    client = client_factory()
    session = _CLISession(app, client, mac, name, model, args.timeout, args.json)

    if args.command == "status":
        code = session.run_status()
    elif args.command == "mode":
        code = session.run_set_mode(MODE_LOOKUP[args.value])
    elif args.command == "cycle":
        code = session.run_cycle_mode()
    elif args.command == "conversation":
        code = session.run_conversation(args.state == "on")
    elif args.command == "watch":
        code = session.run_watch()
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    if code != 0 and session.error_message:
        print(session.error_message, file=sys.stderr)
    return code


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    sys.exit(main())
