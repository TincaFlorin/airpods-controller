"""AirPods Controller — GUI entry point, tray integration, settings, and IPC.

System resources managed by this module:
- Application icon resource: system theme icon for `APP_ID` with fallback to `airpods.svg`.
- System tray icon (`QSystemTrayIcon`) for background running, tooltips, and quick mode switching.
- Persistent user settings (`QSettings` -> `~/.config/AirPods Controller/AirPods Controller.conf`)
  storing listening mode per MAC, window geometry, and user preferences.
- Single-instance local IPC socket (`QLocalServer` / `QLocalSocket`) at
  `$XDG_RUNTIME_DIR/airpods-controller-<uid>` supporting window raise and CLI mode commands.
"""

import argparse
import html
import logging
import os
import re
import sys
from pathlib import Path

from PySide6.QtCore import (
    QByteArray,
    QLockFile,
    QLoggingCategory,
    QObject,
    QRect,
    QSettings,
    QSize,
    QStandardPaths,
    Qt,
    QTimer,
)
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QFontMetrics, QIcon, QPalette
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from bluetooth import BLEBatteryWatcher, L2CAPClient, get_device_product_id, list_paired_devices
from desktop import (
    MPRISController,
    is_autostart_enabled,
    is_flatpak,
    send_desktop_notification,
    set_autostart_enabled,
)
from protocol import (
    APP_VERSION,
    CONVERSATION_PACKETS,
    EAR_IN_CASE,
    EAR_IN_EAR,
    EAR_OUT_OF_EAR,
    MODE_NAMES,
    MODE_PACKETS,
    NOTIFY_REQ_PACKET,
    POD_CASE,
    POD_LEFT,
    POD_RIGHT,
    POD_SINGLE,
    QT_DEBUG_RULES,
    STATUS_CHARGING,
    STATUS_DISCHARGING,
    STATUS_DISCONNECTED,
    UNKNOWN_AIRPODS_MODEL,
    AirPodsModel,
    configure_debug_logging,
    get_airpods_model,
)

log = logging.getLogger("airpods.main")

APP_ID = "io.github.TincaFlorin.airpods-controller"
_HERE = Path(__file__).resolve().parent
_ICON_CANDIDATES = (
    _HERE / "airpods.svg",
    _HERE.parent / "airpods.svg",
    Path(f"/app/share/icons/hicolor/scalable/apps/{APP_ID}.svg"),
)
ICON_PATH = next((p for p in _ICON_CANDIDATES if p.is_file()), _HERE.parent / "airpods.svg")
SINGLE_INSTANCE_TIMEOUT_MS = 200
MAX_IPC_PAYLOAD_BYTES = 4096
BLE_CASE_FALLBACK_TIMEOUT_MS = 12000
CASE_AAP_REFRESH_DELAY_MS = 2500
NO_DEVICE_PLACEHOLDER = "No paired devices found"
LOW_BATTERY_THRESHOLD = 20
LOW_BATTERY_RESET_THRESHOLD = 25
MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
MODE_ORDER = list(MODE_PACKETS.keys())
MODE_LOOKUP = {name.lower(): name for name in MODE_ORDER}

POD_LABELS = {
    POD_LEFT: "Left",
    POD_RIGHT: "Right",
    POD_CASE: "Case",
}
ALL_CARD_LABELS = {
    POD_SINGLE: "Headphones",
    **POD_LABELS,
}

PROGRESS_BAR_STYLE_DEFAULT = (
    "QProgressBar { border: 1px solid rgba(128,128,128,0.35); border-radius: 4px; "
    "background: rgba(128,128,128,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #3b82f6; border-radius: 3px; }"
)
PROGRESS_BAR_STYLE_CHARGING = (
    "QProgressBar { border: 1px solid rgba(34,197,94,0.5); border-radius: 4px; "
    "background: rgba(34,197,94,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #22c55e; border-radius: 3px; }"
)
PROGRESS_BAR_STYLE_LOW = (
    "QProgressBar { border: 1px solid rgba(239,68,68,0.5); border-radius: 4px; "
    "background: rgba(239,68,68,0.12); height: 8px; } "
    "QProgressBar::chunk { background: #ef4444; border-radius: 3px; }"
)
# Style all states explicitly so checked buttons keep identical box geometry, borders, and padding.
MODE_BUTTON_STYLE = (
    "QPushButton { border: 1px solid rgba(128,128,128,0.35); border-radius: 4px; "
    "background-color: rgba(128,128,128,0.12); padding: 4px 10px; } "
    "QPushButton:hover:!checked { background-color: rgba(128,128,128,0.22); } "
    "QPushButton:checked { font-weight: bold; border: 1px solid #3b82f6; "
    "background-color: rgba(59,130,246,0.25); } "
    "QPushButton:disabled { border-color: rgba(128,128,128,0.20); "
    "background-color: rgba(128,128,128,0.06); } "
    "QPushButton:checked:disabled { border-color: rgba(59,130,246,0.45); "
    "background-color: rgba(59,130,246,0.12); }"
)


class _EqualButtonRowLayout(QHBoxLayout):
    """Horizontal row layout that sizes every visible button to identical pixel dimensions."""

    def _visible_items(self) -> list:
        return [
            item
            for i in range(self.count())
            if (item := self.itemAt(i)) is not None and not item.isEmpty()
        ]

    @staticmethod
    def _button_required_size(btn: QPushButton) -> QSize:
        btn.ensurePolished()
        hint = btn.sizeHint()
        font = btn.font()
        if font.bold():
            return hint
        # Account for :checked bold text expansion (notably "Transparency") so active buttons never clip.
        norm_fm = QFontMetrics(font)
        bold_font = QFont(font)
        bold_font.setBold(True)
        bold_fm = QFontMetrics(bold_font)
        extra_w = max(0, bold_fm.horizontalAdvance(btn.text()) - norm_fm.horizontalAdvance(btn.text()))
        extra_h = max(0, bold_fm.height() - norm_fm.height())
        return QSize(hint.width() + extra_w, hint.height() + extra_h)

    def _cell_size(self) -> QSize:
        max_w = 0
        max_h = 0
        for item in self._visible_items():
            widget = item.widget()
            if isinstance(widget, QPushButton):
                req = self._button_required_size(widget)
                max_w = max(max_w, req.width(), widget.minimumWidth())
                max_h = max(max_h, req.height(), widget.minimumHeight())
            else:
                hint = item.sizeHint()
                max_w = max(max_w, hint.width())
                max_h = max(max_h, hint.height())
        return QSize(max_w, max_h)

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation.Horizontal

    def minimumSize(self) -> QSize:
        items = self._visible_items()
        if not items:
            return QSize(0, 0)
        cell = self._cell_size()
        sp = max(0, self.spacing())
        m = self.contentsMargins()
        n = len(items)
        return QSize(
            n * cell.width() + (n - 1) * sp + m.left() + m.right(),
            cell.height() + m.top() + m.bottom(),
        )

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def maximumSize(self) -> QSize:
        items = self._visible_items()
        if not items:
            return QSize(0, 0)
        cell = self._cell_size()
        m = self.contentsMargins()
        max_w = QLayout.maximumSize(self).width()
        return QSize(max_w, cell.height() + m.top() + m.bottom())

    def setGeometry(self, rect: QRect) -> None:
        QLayout.setGeometry(self, rect)
        items = self._visible_items()
        n = len(items)
        if n == 0:
            return
        m = self.contentsMargins()
        inner = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        cell = self._cell_size()
        sp = max(0, self.spacing())
        if n == 1:
            items[0].setGeometry(
                QRect(inner.x(), inner.y(), max(cell.width(), inner.width()), cell.height())
            )
            return
        avail = max(n * cell.width(), inner.width() - (n - 1) * sp)
        item_w = avail // n
        # Put any 0..(n-1) remainder pixels into inter-button gaps so button widths stay identical.
        rem = max(0, inner.width() - n * item_w - (n - 1) * sp)
        x = inner.x()
        for idx, item in enumerate(items):
            item.setGeometry(QRect(x, inner.y(), item_w, cell.height()))
            x += item_w + sp + (1 if idx < rem else 0)


class AirPodsManager(QWidget):
    """Main window for selecting AirPods, switching modes, and monitoring battery."""

    def __init__(self, initial_mode: str | None = None):
        super().__init__()
        self._app_icon = self._load_app_icon()
        self.setWindowIcon(self._app_icon)
        self.setWindowTitle("AirPods Controller")

        # Resource: INI config in ~/.config/AirPods Controller/AirPods Controller.conf
        self.settings = QSettings("AirPods Controller", "AirPods Controller")
        self._has_battery = False
        self._last_case: tuple[int, int] | None = None
        self._last_pods: dict[int, tuple[int, int]] = {}
        self._last_battery_is_ble = False
        self._current_mode: str | None = None
        self._conversation_awareness: bool = False
        self._pending_cli_mode = initial_mode
        self._last_ears: tuple[int, int] | None = None
        self._low_notified: set[int] = set()
        self._quitting = False
        self._model: AirPodsModel = UNKNOWN_AIRPODS_MODEL
        self._model_from_bluez = False

        self.mpris = MPRISController()

        # Transport & discovery helpers (parented to self for Qt lifetime management)
        self.l2cap = L2CAPClient(self)
        self.l2cap.connected.connect(self._on_l2cap_connected)
        self.l2cap.disconnected.connect(self._on_l2cap_disconnected)
        self.l2cap.status_changed.connect(self._on_status_changed)
        self.l2cap.battery_received.connect(lambda pods: self._update_battery(pods, is_ble=False))
        self.l2cap.mode_received.connect(lambda mode: self._set_active_mode(mode, persist=True))
        self.l2cap.ear_detection_received.connect(self._on_ear_detection)
        self.l2cap.conversation_awareness_received.connect(self._on_conversation_awareness)

        self.ble_watcher = BLEBatteryWatcher(self)
        self.ble_watcher.battery_received.connect(self._on_ble_battery)
        self.ble_watcher.model_detected.connect(self._on_ble_model_detected)
        self._waiting_for_ble_case = False
        self._ble_case_timer = QTimer(self)
        self._ble_case_timer.setSingleShot(True)
        self._ble_case_timer.timeout.connect(self._stop_ble_case_fallback)
        self._case_refresh_timer = QTimer(self)
        self._case_refresh_timer.setSingleShot(True)
        self._case_refresh_timer.timeout.connect(self._request_case_battery_refresh)

        self._build_ui()
        self.tray: QSystemTrayIcon | None = None
        self._tray_mode_actions: dict[str, QAction] = {}
        self._tray_conv_action: QAction | None = None
        self._tray_toggle_action: QAction | None = None
        self._setup_tray()

        self._restore_geometry()
        self.refresh_devices()
        self._refresh_device_model()
        self._load_saved_mode()
        self._sync_control_availability()

        QTimer.singleShot(0, self, self.connect_pods)
        QTimer.singleShot(0, self.ble_watcher, self.ble_watcher.start)

    @staticmethod
    def _load_app_icon() -> QIcon:
        """Load the desktop theme icon for APP_ID, falling back to local or Flatpak SVG assets."""
        icon = QIcon.fromTheme(APP_ID)
        if not icon.isNull():
            return icon
        for candidate in (ICON_PATH, *_ICON_CANDIDATES):
            if candidate.is_file():
                file_icon = QIcon(str(candidate))
                if not file_icon.isNull():
                    return file_icon
        return QIcon.fromTheme("audio-headphones")

    def _build_ui(self) -> None:
        """Construct the device selector, battery cards, listening-mode buttons, and options."""
        layout = QVBoxLayout(self)

        conn_row = QHBoxLayout()
        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(240)
        self.device_combo.activated.connect(self._on_device_selected)

        btn_refresh = QPushButton("↻")
        btn_refresh.setToolTip("Refresh Bluetooth devices")
        btn_refresh.setFixedWidth(32)
        btn_refresh.clicked.connect(self.refresh_devices)

        btn_conn = QPushButton("Connect")
        btn_conn.clicked.connect(lambda: self.connect_pods(force=True))

        conn_row.addWidget(self.device_combo, 1)
        conn_row.addWidget(btn_refresh)
        conn_row.addWidget(btn_conn)
        layout.addLayout(conn_row)

        self.batt_lbl = QLabel("Battery: Disconnected")
        layout.addWidget(self.batt_lbl)

        self._pod_cards: dict[int, QFrame] = {}
        self._pod_bars: dict[int, QProgressBar] = {}
        self._pod_labels: dict[int, QLabel] = {}
        cards_row = QHBoxLayout()
        for pod_id, title in ALL_CARD_LABELS.items():
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(8, 6, 8, 6)
            card_layout.setSpacing(4)

            title_lbl = QLabel(title)
            title_lbl.setStyleSheet("font-weight: bold;")
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
            val_lbl = QLabel("—")

            card_layout.addWidget(title_lbl)
            card_layout.addWidget(bar)
            card_layout.addWidget(val_lbl)
            cards_row.addWidget(card, 1)

            card.setVisible(pod_id != POD_SINGLE)
            self._pod_cards[pod_id] = card
            self._pod_bars[pod_id] = bar
            self._pod_labels[pod_id] = val_lbl
        layout.addLayout(cards_row)

        self.device_model_lbl = QLabel("Model: AirPods (Unknown Model)")
        layout.addWidget(self.device_model_lbl)

        self.mode_lbl = QLabel("Mode: —")
        layout.addWidget(self.mode_lbl)

        self.mode_buttons: dict[str, QPushButton] = {}
        mode_row = _EqualButtonRowLayout()
        for name in MODE_ORDER:
            btn = QPushButton(name)
            btn.setCheckable(True)
            btn.setStyleSheet(MODE_BUTTON_STYLE)
            btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _, m=name: self._select_mode(m))
            self.mode_buttons[name] = btn
            mode_row.addWidget(btn)
        layout.addLayout(mode_row)

        opts_row_1 = QHBoxLayout()
        self.conv_chk = QCheckBox("Conversation Awareness")
        self.conv_chk.clicked.connect(self._toggle_conversation_awareness)
        self.autopause_chk = QCheckBox("Auto-pause on ear removal")
        self.autopause_chk.setChecked(self._read_bool_setting("prefs/auto_pause", True))
        self.autopause_chk.toggled.connect(self._on_autopause_toggled)
        opts_row_1.addWidget(self.conv_chk)
        opts_row_1.addWidget(self.autopause_chk)
        layout.addLayout(opts_row_1)

        opts_row_2 = QHBoxLayout()
        self.low_batt_chk = QCheckBox("Low battery alerts (≤20%)")
        self.low_batt_chk.setChecked(self._read_bool_setting("prefs/low_battery_alerts", True))
        self.low_batt_chk.toggled.connect(
            lambda v: self._write_bool_setting("prefs/low_battery_alerts", v)
        )
        self.autostart_chk = QCheckBox("Start on login")
        autostart_enabled = (
            self._read_bool_setting("prefs/autostart", False)
            if is_flatpak()
            else is_autostart_enabled()
        )
        self.autostart_chk.setChecked(autostart_enabled)
        self.autostart_chk.toggled.connect(self._on_autostart_toggled)
        opts_row_2.addWidget(self.low_batt_chk)
        opts_row_2.addWidget(self.autostart_chk)
        layout.addLayout(opts_row_2)

    def _setup_tray(self) -> None:
        """Create the system tray icon and quick-control menu when supported by the desktop."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        self.tray = QSystemTrayIcon(self._app_icon, self)
        menu = QMenu(self)

        mode_group = QActionGroup(menu)
        mode_group.setExclusive(True)
        for name in MODE_ORDER:
            act = QAction(name, menu)
            act.setCheckable(True)
            act.triggered.connect(lambda _, m=name: self._select_mode(m))
            mode_group.addAction(act)
            menu.addAction(act)
            self._tray_mode_actions[name] = act

        menu.addSeparator()
        self._tray_conv_action = QAction("Conversation Awareness", menu)
        self._tray_conv_action.setCheckable(True)
        self._tray_conv_action.triggered.connect(self._toggle_conversation_awareness)
        menu.addAction(self._tray_conv_action)

        menu.addSeparator()
        self._tray_toggle_action = QAction("Hide Window", menu)
        self._tray_toggle_action.triggered.connect(self._toggle_window_visibility)
        menu.addAction(self._tray_toggle_action)

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.quit_application)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        self._update_tray_tooltip()
        log.debug("System tray icon initialized (icon_null=%s)", self._app_icon.isNull())

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_window_visibility()

    def _toggle_window_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.show_and_raise()
        self._sync_tray_toggle_label()

    def show_and_raise(self) -> None:
        """Show, unminimize, and focus the main window."""
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._sync_tray_toggle_label()

    def _sync_tray_toggle_label(self) -> None:
        if self._tray_toggle_action is not None:
            self._tray_toggle_action.setText(
                "Hide Window" if (self.isVisible() and not self.isMinimized()) else "Show Window"
            )

    def _update_tray_tooltip(self) -> None:
        if self.tray is None:
            return
        mode_text = self._current_mode or "—"
        if self._last_pods:
            tooltip_pods = (
                ((POD_SINGLE, "Headphones"),)
                if self._model.is_single_battery
                else ((POD_LEFT, "L"), (POD_RIGHT, "R"), (POD_CASE, "Case"))
            )
            parts = []
            for pod_id, label in tooltip_pods:
                entry = self._last_pods.get(pod_id)
                if entry and entry[1] != STATUS_DISCONNECTED and entry[0] <= 100:
                    bolt = " ⚡" if entry[1] == STATUS_CHARGING else ""
                    parts.append(f"{label}: {entry[0]}%{bolt}")
                else:
                    parts.append(f"{label}: —")
            batt_text = " | ".join(parts)
        else:
            batt_text = self.batt_lbl.text()
        self.tray.setToolTip(f"AirPods Controller ({mode_text})\n{batt_text}")

    def _read_bool_setting(self, key: str, default: bool) -> bool:
        val = self.settings.value(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.lower() in ("1", "true", "yes", "on")
        return bool(val)

    def _write_bool_setting(self, key: str, value: bool) -> None:
        self.settings.setValue(key, value)
        self.settings.sync()

    def _restore_geometry(self) -> None:
        geom = self.settings.value("ui/geometry")
        if isinstance(geom, QByteArray) and not geom.isEmpty():
            self.restoreGeometry(geom)

    def _save_geometry(self) -> None:
        self.settings.setValue("ui/geometry", self.saveGeometry())
        self.settings.sync()

    def _on_autopause_toggled(self, enabled: bool) -> None:
        self._write_bool_setting("prefs/auto_pause", enabled)
        if not enabled:
            self.mpris.clear()

    def _on_autostart_toggled(self, enabled: bool) -> None:
        ok = set_autostart_enabled(enabled, sys.executable, Path(__file__).resolve(), ICON_PATH)
        if not ok:
            self.autostart_chk.blockSignals(True)
            self.autostart_chk.setChecked(not enabled)
            self.autostart_chk.blockSignals(False)
            return
        if is_flatpak():
            self._write_bool_setting("prefs/autostart", enabled)

    def refresh_devices(self) -> None:
        """Populate the device dropdown from paired/known Bluetooth devices."""
        prev_mac = self._selected_mac() if self.device_combo.count() else ""
        devices = list_paired_devices()

        self.device_combo.clear()
        for mac, name in devices:
            self.device_combo.addItem(f"{name} ({mac})", mac)

        if not devices:
            self.device_combo.addItem(NO_DEVICE_PLACEHOLDER, "")
            self.l2cap.stop_retries()
            if not self._has_battery:
                self.batt_lbl.setText(NO_DEVICE_PLACEHOLDER)
                self._update_tray_tooltip()
        else:
            # Preserve previous selection if present, otherwise auto-select the first AirPods entry
            target_idx = 0
            for idx, (mac, name) in enumerate(devices):
                if prev_mac and mac.lower() == prev_mac.lower():
                    target_idx = idx
                    break
                if not prev_mac and "airpods" in name.lower():
                    target_idx = idx
                    break
            self.device_combo.setCurrentIndex(target_idx)

        if self._selected_mac().lower() != prev_mac.lower():
            self._refresh_device_model()
            if not self.l2cap.is_connected():
                self._load_saved_mode()

    def _refresh_device_model(self) -> None:
        """Identify the AirPods generation for the selected MAC and update UI capabilities."""
        mac = self._selected_mac()
        pid = get_device_product_id(mac) if MAC_RE.fullmatch(mac) else None
        self._model_from_bluez = pid is not None
        self._model = get_airpods_model(pid)
        log.debug(
            "Device model resolved (mac=%s, pid=%s): %s",
            mac or "none",
            f"0x{pid:04X}" if pid is not None else "unknown",
            self._model.name,
        )
        self._sync_control_availability()

    def _on_ble_model_detected(self, model_id: int) -> None:
        """Use BLE Proximity Pairing model bytes as a fallback when BlueZ Modalias is unavailable."""
        if not self._selected_mac():
            return
        if not self._model_from_bluez:
            detected = get_airpods_model(model_id)
            if detected != self._model:
                self._model = detected
                self._sync_control_availability()
                self._set_active_mode(self._current_mode)

    def _sync_control_availability(self) -> None:
        """Enable/disable ANC, mode, and feature controls based on connection and AirPods generation."""
        connected = self.l2cap.is_connected()
        supported_modes = set(self._model.supported_modes)

        self.device_model_lbl.setText(f"Model: {self._model.name}")
        for pod_id, card in self._pod_cards.items():
            card.setVisible((pod_id == POD_SINGLE) == self._model.is_single_battery)

        for name, btn in self.mode_buttons.items():
            supported = name in supported_modes
            btn.setEnabled(connected and supported)
            if not supported:
                btn.setToolTip(f"Not supported on {self._model.name}")
            elif not connected:
                btn.setToolTip("Connect to AirPods to switch listening mode")
            else:
                btn.setToolTip(f"Switch to {name}")

        for name, act in self._tray_mode_actions.items():
            act.setEnabled(connected and (name in supported_modes))

        conv_supported = self._model.supports_conversation_awareness
        self.conv_chk.setEnabled(connected and conv_supported)
        if not conv_supported:
            self._sync_conversation_awareness(False)
            self.conv_chk.setToolTip(f"Not supported on {self._model.name}")
        elif not connected:
            self.conv_chk.setToolTip("Connect to AirPods to toggle Conversation Awareness")
        else:
            self.conv_chk.setToolTip("Lower media volume when you start speaking")
        if self._tray_conv_action is not None:
            self._tray_conv_action.setEnabled(connected and conv_supported)
            if not conv_supported:
                self._tray_conv_action.setChecked(False)

    def _selected_mac(self) -> str:
        """Extract the MAC address from the selected combo item or user-edited text."""
        idx = self.device_combo.currentIndex()
        # Only trust itemData when the user hasn't edited the combo box text away from that item
        if idx >= 0 and self.device_combo.currentText() == self.device_combo.itemText(idx):
            data = self.device_combo.itemData(idx)
            if isinstance(data, str):
                return data
        text = self.device_combo.currentText().strip()
        if not text or text == NO_DEVICE_PLACEHOLDER:
            return ""
        match = MAC_RE.search(text)
        return match.group(1) if match else text

    def connect_pods(self, force: bool = False) -> None:
        """Connect to the currently selected Bluetooth MAC over L2CAP."""
        mac = self._selected_mac()
        if not mac:
            self.l2cap.stop_retries()
            if not self._has_battery:
                self.batt_lbl.setText(NO_DEVICE_PLACEHOLDER)
                self._update_tray_tooltip()
            return
        if not MAC_RE.fullmatch(mac):
            self.l2cap.stop_retries()
            self.batt_lbl.setText("Invalid Bluetooth MAC address")
            self._update_tray_tooltip()
            return
        if force and mac.lower() != self.l2cap.target_mac.lower():
            self._reset_battery_state()
            self._refresh_device_model()
            self._load_saved_mode()
        if force or self.batt_lbl.text() in ("Battery: Disconnected", NO_DEVICE_PLACEHOLDER):
            self.batt_lbl.setText("Connecting...")
        self.l2cap.connect_to(mac, force=force)

    def _start_ble_case_fallback(self) -> None:
        """Temporarily run BLE scanning and schedule a one-shot AAP notify refresh when Case is missing."""
        if self._waiting_for_ble_case or not self._model.has_case:
            return
        self._waiting_for_ble_case = True
        log.debug("Starting BLE case fallback scan (L2CAP case battery unavailable)")
        self._ble_case_timer.start(BLE_CASE_FALLBACK_TIMEOUT_MS)
        self._case_refresh_timer.start(CASE_AAP_REFRESH_DELAY_MS)
        self.ble_watcher.start()

    def _request_case_battery_refresh(self) -> None:
        """Re-send NOTIFY_REQ once after docking a single bud if Case battery is still unavailable."""
        if self._waiting_for_ble_case and self.l2cap.is_connected():
            log.debug("Requesting AAP notification refresh for missing Case battery")
            self.l2cap.send_packet(NOTIFY_REQ_PACKET)

    def _stop_ble_case_fallback(self) -> None:
        """Stop temporary BLE/AAP case fallback timers while preserving normal disconnected scanning."""
        self._ble_case_timer.stop()
        self._case_refresh_timer.stop()
        if not self._waiting_for_ble_case:
            return
        self._waiting_for_ble_case = False
        log.debug("Stopping BLE case fallback scan")
        if self.l2cap.is_connected():
            self.ble_watcher.stop()

    def _on_l2cap_connected(self) -> None:
        self._stop_ble_case_fallback()
        self.ble_watcher.stop()  # L2CAP provides 1% precision, so BLE scanning is not needed
        self._sync_control_availability()
        self._set_active_mode(self._current_mode)
        if self._pending_cli_mode is not None:
            mode = self._pending_cli_mode
            self._pending_cli_mode = None
            if mode in self._model.supported_modes:
                target_mac = self.l2cap.target_mac
                QTimer.singleShot(
                    500,
                    self,
                    lambda m=mode, mac=target_mac: (
                        self._select_mode(m)
                        if self.l2cap.is_connected() and self.l2cap.target_mac == mac
                        else None
                    ),
                )

    def _on_l2cap_disconnected(self) -> None:
        self._stop_ble_case_fallback()
        self._has_battery = False
        self._last_ears = None
        self.mpris.clear()
        self._sync_control_availability()
        self._set_active_mode(self._current_mode)
        self.ble_watcher.start()

    def _on_status_changed(self, text: str) -> None:
        if not self._has_battery:
            self.batt_lbl.setText(html.escape(text))
            self._update_tray_tooltip()

    def _on_ble_battery(self, pods: dict[int, tuple[int, int]]) -> None:
        if not self.l2cap.is_connected():
            if not self._selected_mac():
                return
            ble_pid = self.ble_watcher.last_model_id
            if (
                self._model_from_bluez
                and self._model.product_id is not None
                and ble_pid is not None
                and ble_pid != self._model.product_id
            ):
                log.debug(
                    "Ignoring passive BLE frame (ble_pid=0x%04X, expected=0x%04X)",
                    ble_pid,
                    self._model.product_id,
                )
                return
            self._update_battery(pods, is_ble=True)
            return
        if not self._waiting_for_ble_case or not self._model.has_case:
            return
        ble_pid = self.ble_watcher.last_model_id
        if self._model.product_id is None or ble_pid != self._model.product_id:
            log.debug(
                "Ignoring BLE case frame (ble_pid=%s, expected=%s)",
                f"0x{ble_pid:04X}" if ble_pid is not None else "unknown",
                f"0x{self._model.product_id:04X}" if self._model.product_id is not None else "unknown",
            )
            return
        case_entry = pods.get(POD_CASE)
        if case_entry is None or case_entry[1] == STATUS_DISCONNECTED or case_entry[0] > 100:
            return
        log.debug("Resolved Case battery from BLE fallback while L2CAP connected: %s", case_entry)
        self._last_case = case_entry
        self._stop_ble_case_fallback()
        if self._last_pods:
            updated = dict(self._last_pods)
            updated[POD_CASE] = case_entry
            self._render_battery_pods(updated, is_ble=self._last_battery_is_ble)

    def _reset_battery_state(self) -> None:
        self._stop_ble_case_fallback()
        self._has_battery = False
        self._last_case = None
        self._last_pods = {}
        self._low_notified.clear()
        self._last_ears = None
        self.mpris.clear()
        self._sync_conversation_awareness(False)
        self.batt_lbl.setText("Battery: Disconnected")
        for pod_id, bar in self._pod_bars.items():
            bar.setValue(0)
            bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
            self._pod_labels[pod_id].setText("—")

    def _on_device_selected(self, _index: int = -1) -> None:
        """Reload the model capabilities and last known mode for the selected device, then reconnect."""
        self._reset_battery_state()
        self._refresh_device_model()
        self._load_saved_mode()
        self.connect_pods(force=True)

    @staticmethod
    def _mode_settings_key(mac: str) -> str:
        return f"modes/{mac.upper().replace(':', '_')}"

    def _load_saved_mode(self) -> None:
        """Restore the last known listening mode for the selected device MAC."""
        mac = self._selected_mac()
        saved = self.settings.value(self._mode_settings_key(mac)) if mac else None
        mode = saved if isinstance(saved, str) and saved in MODE_NAMES.values() else None
        self._set_active_mode(mode)

    def _save_mode(self, mode: str) -> None:
        """Persist the active listening mode for the currently selected device MAC."""
        mac = self._selected_mac()
        if not mac:
            return
        key = self._mode_settings_key(mac)
        if self.settings.value(key) != mode:
            self.settings.setValue(key, mode)
            self.settings.sync()

    def _select_mode(self, mode: str) -> None:
        """Send an ANC/listening-mode packet and update the active mode indicator."""
        if mode not in MODE_PACKETS or mode not in self._model.supported_modes:
            self._set_active_mode(self._current_mode)
            return
        if self.l2cap.send_packet(MODE_PACKETS[mode]):
            self._set_active_mode(mode, persist=True)
        else:
            # Keep button state synced with the last known mode when disconnected
            self._set_active_mode(self._current_mode)

    def cycle_mode(self) -> None:
        """Switch to the next supported listening mode for the active AirPods generation."""
        supported = [m for m in MODE_ORDER if m in self._model.supported_modes]
        if not supported:
            return
        if self._current_mode in supported:
            next_idx = (supported.index(self._current_mode) + 1) % len(supported)
        else:
            next_idx = 0
        self._select_mode(supported[next_idx])

    def _set_active_mode(self, mode: str | None, persist: bool = False) -> None:
        """Highlight the active listening-mode button, tray item, and mode label."""
        if not self._model.supported_modes:
            self._current_mode = None
            self.mode_lbl.setText(f"Mode: Not supported ({self._model.name})")
            for btn in self.mode_buttons.values():
                btn.setChecked(False)
            for act in self._tray_mode_actions.values():
                act.setChecked(False)
            self._update_tray_tooltip()
            return

        effective_mode = mode if mode in self._model.supported_modes else None
        self._current_mode = effective_mode
        if effective_mode is None:
            self.mode_lbl.setText("Mode: —")
        elif not self.l2cap.is_connected():
            self.mode_lbl.setText(f"Mode: {effective_mode} (Last known)")
        else:
            self.mode_lbl.setText(f"Mode: {effective_mode}")

        for name, btn in self.mode_buttons.items():
            btn.setChecked(name == effective_mode)
        for name, act in self._tray_mode_actions.items():
            act.setChecked(name == effective_mode)

        if persist and effective_mode is not None:
            self._save_mode(effective_mode)
        self._update_tray_tooltip()

    def _toggle_conversation_awareness(self, checked: bool) -> None:
        if not self._model.supports_conversation_awareness:
            self._sync_conversation_awareness(False)
            return
        if self.l2cap.send_packet(CONVERSATION_PACKETS[bool(checked)]):
            self._sync_conversation_awareness(bool(checked))
        else:
            self._sync_conversation_awareness(self._conversation_awareness)

    def _on_conversation_awareness(self, enabled: bool) -> None:
        self._sync_conversation_awareness(enabled)

    def _sync_conversation_awareness(self, enabled: bool) -> None:
        self._conversation_awareness = bool(enabled)
        self.conv_chk.setChecked(self._conversation_awareness)
        if self._tray_conv_action is not None:
            self._tray_conv_action.setChecked(self._conversation_awareness)

    def _on_ear_detection(self, ears: tuple[int, int]) -> None:
        """Pause active MPRIS2 media when an earbud is removed and resume when replaced."""
        primary, secondary = ears
        both_in = primary == EAR_IN_EAR and secondary == EAR_IN_EAR
        any_in = primary == EAR_IN_EAR or secondary == EAR_IN_EAR

        if not self.autopause_chk.isChecked():
            self.mpris.clear()
        else:
            if self._last_ears is None:
                # If AirPods did not emit an initial (0, 0) packet before one bud was removed
                if ears in ((EAR_IN_EAR, EAR_OUT_OF_EAR), (EAR_OUT_OF_EAR, EAR_IN_EAR)):
                    self.mpris.pause_playing()
            else:
                prev_both_in = (
                    self._last_ears[0] == EAR_IN_EAR and self._last_ears[1] == EAR_IN_EAR
                )
                prev_any_in = (
                    self._last_ears[0] == EAR_IN_EAR or self._last_ears[1] == EAR_IN_EAR
                )
                if (prev_both_in and not both_in) or (prev_any_in and not any_in):
                    self.mpris.pause_playing()
                elif (not prev_both_in and both_in) or (not prev_any_in and any_in):
                    self.mpris.resume_paused()
        self._last_ears = ears

    @staticmethod
    def _format_pod_status(name: str, entry: tuple[int, int] | None) -> str:
        """Format battery percentage and charging indicator for a single component."""
        if entry is None:
            return f"{name}: ?%"
        level, status = entry
        if status == STATUS_DISCONNECTED or level > 100:
            return f"{name}: Disconnected" if (level > 100 or level == 0) else f"{name}: {level}% (Disconnected)"
        if status == STATUS_CHARGING:
            return f'{name}: <span style="color: #22c55e;">{level}% ⚡</span>'
        return f"{name}: {level}%"

    def _active_pod_labels(self) -> dict[int, str]:
        return {POD_SINGLE: "Headphones"} if self._model.is_single_battery else POD_LABELS

    def _update_pod_cards(self, pods: dict[int, tuple[int, int]]) -> None:
        for pod_id in self._active_pod_labels():
            entry = pods.get(pod_id)
            bar = self._pod_bars[pod_id]
            lbl = self._pod_labels[pod_id]
            if entry is None:
                bar.setValue(0)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
                lbl.setText("?%")
                continue
            level, status = entry
            if status == STATUS_DISCONNECTED or level > 100:
                bar.setValue(level if level <= 100 else 0)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_DEFAULT)
                lbl.setText("Disconnected")
            elif status == STATUS_CHARGING:
                bar.setValue(level)
                bar.setStyleSheet(PROGRESS_BAR_STYLE_CHARGING)
                lbl.setText(f'<span style="color: #22c55e;">{level}% ⚡</span>')
            else:
                bar.setValue(level)
                bar.setStyleSheet(
                    PROGRESS_BAR_STYLE_LOW if level <= LOW_BATTERY_THRESHOLD else PROGRESS_BAR_STYLE_DEFAULT
                )
                lbl.setText(f"{level}%")

    def _check_low_battery(self, pods: dict[int, tuple[int, int]]) -> None:
        """Notify once per pod when discharging at or below `LOW_BATTERY_THRESHOLD`."""
        if self._last_battery_is_ble:
            return
        for pod_id, name in self._active_pod_labels().items():
            entry = pods.get(pod_id)
            if entry is None:
                continue
            level, status = entry
            if status == STATUS_DISCONNECTED or level > 100:
                continue
            if status == STATUS_CHARGING or level > LOW_BATTERY_RESET_THRESHOLD:
                self._low_notified.discard(pod_id)
                continue
            if level <= LOW_BATTERY_THRESHOLD and pod_id not in self._low_notified:
                self._low_notified.add(pod_id)
                if self.low_batt_chk.isChecked():
                    self._notify("AirPods Low Battery", f"{name} battery is at {level}%.")

    def _notify(self, title: str, body: str) -> None:
        if self.tray is not None and self.tray.isVisible():
            self.tray.showMessage(title, body, self._app_icon, 5000)
        else:
            send_desktop_notification(title, body)

    def _render_battery_pods(self, resolved_pods: dict[int, tuple[int, int] | None], is_ble: bool) -> None:
        """Render resolved pod entries to labels, cards, low-battery alerts, and tray tooltip."""
        suffix = " (BLE)" if is_ble else ""
        if self._model.is_single_battery:
            single_entry = resolved_pods.get(POD_SINGLE)
            self._last_pods = {POD_SINGLE: single_entry} if single_entry is not None else {}
            self.batt_lbl.setText(self._format_pod_status("Headphones", single_entry) + suffix)
        else:
            self._last_pods = {k: v for k, v in resolved_pods.items() if v is not None}
            parts = [
                self._format_pod_status("L", resolved_pods.get(POD_LEFT)),
                self._format_pod_status("R", resolved_pods.get(POD_RIGHT)),
                self._format_pod_status("Case", resolved_pods.get(POD_CASE)),
            ]
            self.batt_lbl.setText(" | ".join(parts) + suffix)

        self._update_pod_cards(self._last_pods)
        self._check_low_battery(self._last_pods)
        self._update_tray_tooltip()

    def _update_battery(self, pods: dict[int, tuple[int, int]], is_ble: bool = False) -> None:
        """Render battery levels for Left/Right/Case or single-unit AirPods Max."""
        self._has_battery = True
        self._last_battery_is_ble = is_ble

        if self._model.is_single_battery:
            single_entry = pods.get(POD_SINGLE) or pods.get(POD_RIGHT) or pods.get(POD_LEFT)
            self._render_battery_pods({POD_SINGLE: single_entry}, is_ble=is_ble)
            return

        case_entry = pods.get(POD_CASE)
        if case_entry is not None and case_entry[1] != STATUS_DISCONNECTED and case_entry[0] <= 100:
            if not is_ble:
                self._last_case = case_entry
                self._stop_ble_case_fallback()
        else:
            if not is_ble and self.l2cap.is_connected():
                bud_in_case = any(
                    entry is not None and entry[1] == STATUS_CHARGING
                    for entry in (pods.get(POD_LEFT), pods.get(POD_RIGHT))
                ) or (self._last_ears is not None and EAR_IN_CASE in self._last_ears)
                if bud_in_case:
                    self._start_ble_case_fallback()
            if self._last_case is not None:
                # The case has no Bluetooth radio of its own; keep its last known level when buds are removed.
                case_entry = (self._last_case[0], STATUS_DISCHARGING)

        resolved_pods = {
            POD_LEFT: pods.get(POD_LEFT),
            POD_RIGHT: pods.get(POD_RIGHT),
            POD_CASE: case_entry,
        }
        self._render_battery_pods(resolved_pods, is_ble=is_ble)

    def handle_ipc_command(self, cmd: str) -> None:
        """Execute a command received from a secondary CLI invocation over `QLocalServer`."""
        cmd = cmd.strip()
        if cmd.startswith("MODE:"):
            target = MODE_LOOKUP.get(cmd[5:].strip().lower())
            if target:
                self._select_mode(target)
            return
        if cmd == "CYCLE":
            self.cycle_mode()
            return
        self.show_and_raise()

    def _shutdown_resources(self) -> None:
        """Stop Bluetooth timers/sockets, hide tray icon, and persist window geometry."""
        self._save_geometry()
        self._stop_ble_case_fallback()
        self.ble_watcher.stop()
        self.l2cap.close()
        if self.tray is not None:
            self.tray.hide()

    def quit_application(self) -> None:
        """Exit the application cleanly from the tray menu."""
        self._quitting = True
        self._shutdown_resources()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:
        """Minimize to the system tray on window close unless explicitly quitting."""
        if not self._quitting and self.tray is not None and self.tray.isVisible():
            self._save_geometry()
            self.hide()
            self._sync_tray_toggle_label()
            event.ignore()
            return
        self._shutdown_resources()
        super().closeEvent(event)


def _dispatch_ipc_conn(window: AirPodsManager, conn: QLocalSocket) -> None:
    """Read, close, and dispatch a single `QLocalSocket` IPC connection."""
    try:
        payload = bytes(conn.read(MAX_IPC_PAYLOAD_BYTES)).decode("utf-8", errors="replace")
    finally:
        conn.close()
        conn.deleteLater()
    commands = [line for line in payload.splitlines() if line.strip()]
    log.debug("IPC connection received %d command(s): %s", len(commands), commands or ["RAISE"])
    if not commands:
        window.show_and_raise()
    else:
        for cmd in commands:
            window.handle_ipc_command(cmd)


def _handle_ipc_connections(window: AirPodsManager, server: QLocalServer) -> None:
    """Read CLI commands from incoming local-socket connections without blocking the UI thread."""
    while server.hasPendingConnections():
        conn = server.nextPendingConnection()
        if conn is None:
            continue
        if conn.bytesAvailable() > 0 or conn.state() != QLocalSocket.LocalSocketState.ConnectedState:
            _dispatch_ipc_conn(window, conn)
            continue

        handled = False
        timer = QTimer(conn if isinstance(conn, QObject) else window)
        timer.setSingleShot(True)

        def finish_async(
            w: AirPodsManager = window, c: QLocalSocket = conn, t: QTimer = timer
        ) -> None:
            nonlocal handled
            if handled:
                return
            handled = True
            t.stop()
            _dispatch_ipc_conn(w, c)

        conn.readyRead.connect(finish_async)
        conn.disconnected.connect(finish_async)
        timer.timeout.connect(finish_async)
        timer.start(100)


def _single_instance_socket_path() -> str:
    """Return the per-user QLocalServer socket path inside XDG_RUNTIME_DIR or a 0700 cache dir."""
    base_name = f"airpods-controller-{os.getuid()}"
    runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    if runtime_dir:
        return os.path.join(runtime_dir, base_name)
    cache_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
    private_dir = (
        os.path.join(cache_dir, "ipc")
        if cache_dir
        else os.path.join(os.path.expanduser("~"), ".cache", "airpods-controller")
    )
    os.makedirs(private_dir, mode=0o700, exist_ok=True)
    os.chmod(private_dir, 0o700)
    return os.path.join(private_dir, base_name)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AirPods Controller")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"AirPods Controller {APP_VERSION}",
    )
    parser.add_argument(
        "--mode",
        choices=list(MODE_LOOKUP.keys()),
        type=str.lower,
        help="Switch listening mode (sends via IPC if already running)",
    )
    parser.add_argument(
        "--cycle-mode",
        action="store_true",
        help="Cycle to the next listening mode on the running instance",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Start hidden in the system tray when available",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Enable verbose debug logging to stderr (Bluetooth, D-Bus, IPC, and Qt logs)",
    )
    args, _unknown = parser.parse_known_args(argv)
    return args


def _build_dark_palette() -> QPalette:
    """Return a dark Fusion palette for sandboxes where Qt receives only a dark color-scheme hint."""
    palette = QPalette()
    window = QColor("#202326")
    base = QColor("#1b1e21")
    alt_base = QColor("#262a2e")
    button = QColor("#2b3035")
    text = QColor("#f3f4f6")
    disabled_text = QColor("#7b828b")
    highlight = QColor("#3b82f6")

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        palette.setColor(group, QPalette.ColorRole.Window, window)
        palette.setColor(group, QPalette.ColorRole.WindowText, text)
        palette.setColor(group, QPalette.ColorRole.Base, base)
        palette.setColor(group, QPalette.ColorRole.AlternateBase, alt_base)
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, button)
        palette.setColor(group, QPalette.ColorRole.ToolTipText, text)
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, QColor("#9ca3af"))
        palette.setColor(group, QPalette.ColorRole.Text, text)
        palette.setColor(group, QPalette.ColorRole.Button, button)
        palette.setColor(group, QPalette.ColorRole.ButtonText, text)
        palette.setColor(group, QPalette.ColorRole.BrightText, QColor("#ffffff"))
        palette.setColor(group, QPalette.ColorRole.Light, QColor("#3a4046"))
        palette.setColor(group, QPalette.ColorRole.Midlight, QColor("#31363c"))
        palette.setColor(group, QPalette.ColorRole.Mid, QColor("#262a2e"))
        palette.setColor(group, QPalette.ColorRole.Dark, QColor("#15171a"))
        palette.setColor(group, QPalette.ColorRole.Shadow, QColor("#0d0f11"))
        palette.setColor(group, QPalette.ColorRole.Link, QColor("#60a5fa"))
        palette.setColor(group, QPalette.ColorRole.LinkVisited, QColor("#93c5fd"))
        palette.setColor(group, QPalette.ColorRole.Highlight, highlight)
        palette.setColor(group, QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        palette.setColor(group, QPalette.ColorRole.Accent, highlight)

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.AlternateBase, alt_base)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, QColor("#24282c"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Highlight, QColor("#374151"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.HighlightedText, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText, disabled_text)
    return palette


def _apply_system_color_scheme(
    app: QApplication, native_palette: QPalette, scheme: Qt.ColorScheme
) -> None:
    """Apply a dark palette when the system requests dark mode but Qt kept a light default palette."""
    if native_palette.color(QPalette.ColorRole.Window).lightness() < 128:
        return
    app.setPalette(_build_dark_palette() if scheme == Qt.ColorScheme.Dark else native_palette)


def _install_color_scheme_sync(app: QApplication) -> None:
    """Sync application palette with `QStyleHints.colorScheme()` (needed inside Flatpak portals)."""
    native_palette = QPalette(app.palette())
    hints = app.styleHints()
    _apply_system_color_scheme(app, native_palette, hints.colorScheme())
    hints.colorSchemeChanged.connect(
        lambda scheme: _apply_system_color_scheme(app, native_palette, scheme)
    )


def main() -> int:
    """Start the AirPods Controller GUI, or send IPC commands to the existing instance."""
    args = _parse_args(sys.argv[1:])
    debug_enabled = configure_debug_logging(args.debug)
    requested_mode = MODE_LOOKUP.get(args.mode) if args.mode else None

    app = QApplication(sys.argv)
    app.setApplicationName("AirPods Controller")
    app.setApplicationVersion(APP_VERSION)
    app.setDesktopFileName(APP_ID)
    if debug_enabled:
        QLoggingCategory.setFilterRules(QT_DEBUG_RULES)
        log.debug(
            "Starting AirPods Controller v%s (flatpak=%s, python=%s, qpa=%s, desktop=%s, tray_available=%s)",
            APP_VERSION,
            is_flatpak(),
            sys.version.split()[0],
            app.platformName(),
            os.environ.get("XDG_CURRENT_DESKTOP", ""),
            QSystemTrayIcon.isSystemTrayAvailable(),
        )
    _install_color_scheme_sync(app)

    # Resource: Local UNIX domain socket used to enforce a single running GUI instance & CLI IPC
    server_name = _single_instance_socket_path()
    log.debug("Using IPC socket path: %s", server_name)
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(SINGLE_INSTANCE_TIMEOUT_MS):
        log.debug("Connected to existing instance via IPC; forwarding command")
        if requested_mode:
            probe.write(f"MODE:{requested_mode}\n".encode("utf-8"))
        elif args.cycle_mode:
            probe.write(b"CYCLE\n")
        else:
            probe.write(b"RAISE\n")
        probe.waitForBytesWritten(SINGLE_INSTANCE_TIMEOUT_MS)
        probe.disconnectFromServer()
        return 0

    # Guard stale socket cleanup with an advisory PID lock so a slow primary instance isn't clobbered.
    instance_lock = QLockFile(f"{server_name}.lock")
    instance_lock.setStaleLockTime(0)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if instance_lock.tryLock(0):
        app.aboutToQuit.connect(instance_lock.unlock)
        QLocalServer.removeServer(server_name)
        if not server.listen(server_name):
            log.debug("QLocalServer listen failed: %s", server.errorString())
            print(f"Warning: single-instance IPC disabled ({server.errorString()})", file=sys.stderr)
        else:
            log.debug("QLocalServer listening on %s", server_name)
            app.aboutToQuit.connect(server.close)
    else:
        log.debug("Another instance holds %s.lock; retrying IPC handoff", server_name)
        probe.connectToServer(server_name)
        if probe.waitForConnected(SINGLE_INSTANCE_TIMEOUT_MS):
            if requested_mode:
                probe.write(f"MODE:{requested_mode}\n".encode("utf-8"))
            elif args.cycle_mode:
                probe.write(b"CYCLE\n")
            else:
                probe.write(b"RAISE\n")
            probe.waitForBytesWritten(SINGLE_INSTANCE_TIMEOUT_MS)
            probe.disconnectFromServer()
        return 0

    window = AirPodsManager(initial_mode=requested_mode)
    app.setQuitOnLastWindowClosed(window.tray is None or not window.tray.isVisible())
    app.aboutToQuit.connect(window._shutdown_resources)
    server.newConnection.connect(lambda: _handle_ipc_connections(window, server))

    if args.tray and window.tray is not None and window.tray.isVisible():
        window._sync_tray_toggle_label()
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
