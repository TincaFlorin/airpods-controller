"""Apple Accessory Protocol (AAP) and BLE Proximity Pairing packet definitions and parsers.

This module is pure Python (no Qt or socket dependencies) so packet framing,
model capability profiles, and battery/mode/sensor decoding can be maintained and
unit-tested independently.
"""

from dataclasses import dataclass
import logging
import os
import re
import sys

APP_VERSION = "0.1.2"
DEBUG_ENV_VAR = "AIRPODS_DEBUG"
QT_DEBUG_RULES = "qt.bluetooth*=true\nqt.dbus*=true"

logging.getLogger("airpods").addHandler(logging.NullHandler())


def is_debug_enabled() -> bool:
    """Return True when verbose debug logging is enabled via `AIRPODS_DEBUG`."""
    return os.environ.get(DEBUG_ENV_VAR, "").strip().lower() in ("1", "true", "yes", "on")


def configure_debug_logging(enabled: bool = False) -> bool:
    """Configure stderr debug logging for the `airpods.*` hierarchy and Qt env rules."""
    active = enabled or is_debug_enabled()
    logger = logging.getLogger("airpods")
    debug_handlers = [h for h in logger.handlers if getattr(h, "_airpods_debug", False)]
    if not active:
        logger.setLevel(logging.WARNING)
        for handler in debug_handlers:
            logger.removeHandler(handler)
        return False

    if debug_handlers:
        debug_handlers[0].setStream(sys.stderr)
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler._airpods_debug = True  # type: ignore[attr-defined]
        handler.setFormatter(
            logging.Formatter("%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
        )
        logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    os.environ[DEBUG_ENV_VAR] = "1"
    os.environ.setdefault("QT_LOGGING_RULES", QT_DEBUG_RULES.replace("\n", ";"))
    return True

# Bluetooth Classic L2CAP Protocol/Service Multiplexer (PSM) for Apple Accessory Protocol
AAP_PSM = 0x1001

# Apple Inc. Bluetooth SIG Company Identifier used in BLE manufacturer-specific data
APPLE_MANUFACTURER_ID = 0x004C
BLE_PROXIMITY_PREFIX = b"\x07\x19"

# Incoming AAP packet headers over L2CAP
BATTERY_PACKET_HEADER = b"\x04\x00\x04\x00\x04\x00"
EAR_DETECTION_HEADER = b"\x04\x00\x04\x00\x06\x00"
MODE_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x0d"
CONVERSATION_PACKET_HEADER = b"\x04\x00\x04\x00\x09\x00\x28"
HANDSHAKE_ACK_HEADER = b"\x01\x00\x04\x00"
FEATURES_ACK_HEADER = b"\x04\x00\x04\x00\x2b\x00"

# Outgoing AAP control packets over L2CAP (PSM 0x1001)
HANDSHAKE_PACKET = b"\x00\x00\x04\x00\x01\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00"
SET_FEATURES_PACKET = b"\x04\x00\x04\x00\x4d\x00\xff\x00\x00\x00\x00\x00\x00\x00"
NOTIFY_REQ_PACKET = b"\x04\x00\x04\x00\x0f\x00\xff\xff\xff\xff"  # Subscribe to battery/mode updates

# Listening mode byte values in AAP 0x09 0x00 0x0D packets
MODE_NAMES = {
    1: "Off",
    2: "ANC",
    3: "Transparency",
    4: "Adaptive",
}

# Listening mode control packets exposed in the UI
MODE_PACKETS = {
    "Off": b"\x04\x00\x04\x00\x09\x00\x0d\x01\x00\x00\x00",
    "ANC": b"\x04\x00\x04\x00\x09\x00\x0d\x02\x00\x00\x00",
    "Transparency": b"\x04\x00\x04\x00\x09\x00\x0d\x03\x00\x00\x00",
    "Adaptive": b"\x04\x00\x04\x00\x09\x00\x0d\x04\x00\x00\x00",
}

# Conversational Awareness control packets (AAP 0x09 0x00 0x28)
CONVERSATION_PACKETS = {
    True: b"\x04\x00\x04\x00\x09\x00\x28\x01\x00\x00\x00",
    False: b"\x04\x00\x04\x00\x09\x00\x28\x02\x00\x00\x00",
}

# Ear detection pod placement states (AAP 0x06 0x00)
EAR_IN_EAR = 0
EAR_OUT_OF_EAR = 1
EAR_IN_CASE = 2

# Pod identifiers used in AAP battery packets
# (0x01 = Single headset e.g. AirPods Max, 0x02 = Right, 0x04 = Left, 0x08 = Case)
POD_SINGLE = 1
POD_RIGHT = 2
POD_LEFT = 4
POD_CASE = 8
VALID_POD_IDS = frozenset((POD_SINGLE, POD_RIGHT, POD_LEFT, POD_CASE))

# Battery charging/connection states reported by both AAP and BLE parsing
STATUS_CHARGING = 1
STATUS_DISCHARGING = 2
STATUS_DISCONNECTED = 4

APPLE_MODALIAS_RE = re.compile(r"v004[Cc]p([0-9A-Fa-f]{4})")

ALL_MODES: tuple[str, ...] = ("Off", "ANC", "Transparency", "Adaptive")
PRO_GEN1_MODES: tuple[str, ...] = ("Off", "ANC", "Transparency")


@dataclass(frozen=True)
class AirPodsModel:
    """Hardware capability profile for an AirPods generation identified by Apple Product ID."""

    product_id: int | None
    name: str
    supported_modes: tuple[str, ...]
    supports_conversation_awareness: bool
    has_case: bool = True
    is_single_battery: bool = False


# Apple Bluetooth Product IDs (Vendor 0x004C) across AirPods generations
AIRPODS_MODELS: dict[int, AirPodsModel] = {
    0x2002: AirPodsModel(0x2002, "AirPods (1st Gen)", (), False),
    0x200F: AirPodsModel(0x200F, "AirPods (2nd Gen)", (), False),
    0x2013: AirPodsModel(0x2013, "AirPods (3rd Gen)", (), False),
    0x2019: AirPodsModel(0x2019, "AirPods 4", (), False),
    0x201B: AirPodsModel(0x201B, "AirPods 4 (ANC)", ALL_MODES, True),
    0x200E: AirPodsModel(0x200E, "AirPods Pro (1st Gen)", PRO_GEN1_MODES, False),
    0x2014: AirPodsModel(0x2014, "AirPods Pro 2 (Lightning)", ALL_MODES, True),
    0x2024: AirPodsModel(0x2024, "AirPods Pro 2 (USB-C)", ALL_MODES, True),
    0x2027: AirPodsModel(0x2027, "AirPods Pro 3", ALL_MODES, True),
    0x200A: AirPodsModel(
        0x200A, "AirPods Max (Lightning)", PRO_GEN1_MODES, False, has_case=False, is_single_battery=True
    ),
    0x201F: AirPodsModel(
        0x201F, "AirPods Max (USB-C)", PRO_GEN1_MODES, False, has_case=False, is_single_battery=True
    ),
}

# Permissive fallback when BlueZ/BLE does not expose an Apple Product ID
UNKNOWN_AIRPODS_MODEL = AirPodsModel(None, "AirPods (Unknown Model)", ALL_MODES, True)


def get_airpods_model(product_id: int | None) -> AirPodsModel:
    """Return the capability profile for `product_id`, or `UNKNOWN_AIRPODS_MODEL` if unknown."""
    if product_id is None:
        return UNKNOWN_AIRPODS_MODEL
    return AIRPODS_MODELS.get(product_id, UNKNOWN_AIRPODS_MODEL)


def parse_apple_modalias(modalias: str) -> int | None:
    """Extract the Apple Bluetooth Product ID from a BlueZ Modalias string (e.g. `bluetooth:v004Cp2014d...`)."""
    match = APPLE_MODALIAS_RE.search(modalias)
    if not match:
        return None
    return int(match.group(1), 16)


def parse_ble_model_id(raw: bytes) -> int | None:
    """Extract the 16-bit little-endian Apple model ID from BLE Proximity Pairing data (bytes 3-4)."""
    if len(raw) < 5 or not raw.startswith(BLE_PROXIMITY_PREFIX):
        return None
    return raw[3] | (raw[4] << 8)


def ble_nibble_to_entry(nibble: int, charging_status: int) -> tuple[int, int]:
    """Convert a 4-bit BLE battery nibble (0-10 in 10% steps, >10 disconnected) to `(level, status)`."""
    if nibble > 10:
        return (255, STATUS_DISCONNECTED)
    return (min(nibble * 10, 100), charging_status)


def parse_ble_battery(raw: bytes) -> dict[int, tuple[int, int]] | None:
    """Parse Apple Proximity Pairing (0x0719) BLE manufacturer data into pod battery entries."""
    if len(raw) < 27 or not raw.startswith(BLE_PROXIMITY_PREFIX):
        return None

    # Apple Proximity Pairing layout (manufacturer ID 0x004C, prefix 0x07 0x19):
    # - Byte 5 bit 5 (0x20): 0 means left/right nibbles are swapped ("flipped")
    # - Byte 6: upper nibble = one bud's battery (0-10 in 10% steps), lower nibble = other bud
    # - Byte 7: bits 4-5 = bud charging flags, bit 6 (0x40) = case charging, lower nibble = case level
    flipped = (raw[5] & 0x20) == 0
    pod_hi = (raw[6] >> 4) & 0x0F
    pod_lo = raw[6] & 0x0F
    chg_hi = STATUS_CHARGING if (raw[7] & 0x20) else STATUS_DISCHARGING
    chg_lo = STATUS_CHARGING if (raw[7] & 0x10) else STATUS_DISCHARGING

    left_lvl, left_chg = (pod_hi, chg_hi) if flipped else (pod_lo, chg_lo)
    right_lvl, right_chg = (pod_lo, chg_lo) if flipped else (pod_hi, chg_hi)
    case_lvl = raw[7] & 0x0F
    case_chg = STATUS_CHARGING if (raw[7] & 0x40) else STATUS_DISCHARGING

    return {
        POD_LEFT: ble_nibble_to_entry(left_lvl, left_chg),
        POD_RIGHT: ble_nibble_to_entry(right_lvl, right_chg),
        POD_CASE: ble_nibble_to_entry(case_lvl, case_chg),
    }


def parse_aap_battery(data: bytes) -> dict[int, tuple[int, int]] | None:
    """Parse an L2CAP AAP battery notification packet into pod battery entries."""
    if not data.startswith(BATTERY_PACKET_HEADER) or len(data) < 12:
        return None
    count = data[6]
    if count == 0:
        return None
    # Starting at byte 7, each pod occupies a 5-byte record: [pod_id, ?, level, status, ?]
    limit = min(len(data) - 4, 7 + count * 5)
    pods = {
        data[i]: (data[i + 2], data[i + 3])
        for i in range(7, limit, 5)
        if data[i] in VALID_POD_IDS
    }
    return pods or None


def parse_aap_mode(data: bytes) -> str | None:
    """Parse an L2CAP AAP listening-mode notification packet into a mode name."""
    if not data.startswith(MODE_PACKET_HEADER) or len(data) < 8:
        return None
    return MODE_NAMES.get(data[7])


def parse_aap_ear_detection(data: bytes) -> tuple[int, int] | None:
    """Parse an L2CAP AAP ear-detection packet into `(primary_state, secondary_state)`."""
    if not data.startswith(EAR_DETECTION_HEADER) or len(data) < 8:
        return None
    return (data[6], data[7])


def parse_aap_conversation_awareness(data: bytes) -> bool | None:
    """Parse an L2CAP AAP Conversational Awareness notification (`True`=on, `False`=off)."""
    if not data.startswith(CONVERSATION_PACKET_HEADER) or len(data) < 8:
        return None
    if data[7] == 1:
        return True
    if data[7] == 2:
        return False
    return None
