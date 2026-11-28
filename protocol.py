"""Apple Accessory Protocol (AAP) and BLE Proximity Pairing packet definitions and parsers.

This module is pure Python (no Qt or socket dependencies) so packet framing and
battery/mode/sensor decoding can be maintained and unit-tested independently.
"""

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

# Pod identifiers used in AAP battery packets (0x02 = Right, 0x04 = Left, 0x08 = Case)
POD_RIGHT = 2
POD_LEFT = 4
POD_CASE = 8

# Battery charging/connection states reported by both AAP and BLE parsing
STATUS_CHARGING = 1
STATUS_DISCHARGING = 2
STATUS_DISCONNECTED = 4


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
    # Starting at byte 7, each pod occupies a 5-byte record: [pod_id, ?, level, status, ?]
    return {data[i]: (data[i + 2], data[i + 3]) for i in range(7, len(data) - 4, 5)}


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
