"""Wire-level constants, framing and attribute codecs for the Dyson BLE light protocol.

The protocol was reverse-engineered from the MyDyson app by others; see
docs/PROTOCOL.md for the summary and credits. Everything in this file is pure
(no I/O) so it can be unit tested.
"""

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from typing import Literal

_UUID_TEMPLATE = "2dd1%s-1c37-452d-8979-d1b4a787d0a4"


def _uuid(short: str) -> str:
    return _UUID_TEMPLATE % short


# Auth handshake + secure channel (write-without-response, notify). Fragmented.
CHAR_AUTH = _uuid("0011")
# Signal strength (int8 dBm), readable without authentication.
CHAR_RSSI = _uuid("0013")
# Attribute channel (write-without-response, notify). Framed TLV messages.
CHAR_WRITE_ATTR = _uuid("0021")
# Brightness as a percentage, uint8. Read-only reference; we write lumens instead.
CHAR_BRIGHTNESS_PCT = _uuid("1000")
# Colour temperature in Kelvin, uint16 LE.
CHAR_COLOR_TEMP = _uuid("1001")
# Power, uint8: 0 = off, 1 = on.
CHAR_POWER = _uuid("1005")
# Auto brightness ("Auto" button), uint8: 0/1.
CHAR_AUTO_BRIGHTNESS = _uuid("1006")
# Movement mode, uint8: 0/1.
CHAR_MOVEMENT = _uuid("1007")
# Brightness in lumens, uint16 LE (100-1000 lm on CD06/CF06).
CHAR_BRIGHTNESS_LM = _uuid("1009")


class MsgType(IntEnum):
    """Logical message types carried on the auth and attribute channels."""

    REAUTH_PAYLOAD_A = 0x06
    REAUTH_PAYLOAD_B = 0x07
    REAUTH_PAYLOAD_C = 0x08
    REQUEST_PRODUCT_INFO = 0x0A
    PRODUCT_INFO = 0x0B
    CONNECTION_ESTABLISHED = 0x26
    SET_CLOCK = 0x80
    CLOCK_ACK = 0x53
    ATTRIBUTE_GET = 0x90
    ATTRIBUTE_VALUE = 0x91
    ATTRIBUTE_SET = 0x93
    ATTRIBUTE_ACK = 0x94
    ATTRIBUTE_SUBSCRIBE = 0x96
    ATTRIBUTE_REPORT = 0x97
    SUBSCRIBE_ACK = 0x98


# Daylight tracking flag on the attribute channel. One byte.
ATTR_DAYLIGHT = 0x2013

type Preset = Literal["study", "relax", "precision"]

# Preset modes; mutually exclusive and each one byte on/off.
PRESETS: dict[Preset, int] = {
    "study": 0x201E,
    "relax": 0x201F,
    "precision": 0x2021,
}


def preset_for_attribute(attribute: int) -> Preset | None:
    """Return the preset name for an attribute id, if it is a preset."""
    for name, attr_id in PRESETS.items():
        if attr_id == attribute:
            return name
    return None


# Lamp capability limits for the CD06 / CF06 Lightcycle & Solarcycle Morph.
MIN_KELVIN = 2700
MAX_KELVIN = 6500
MIN_LUMENS = 100
MAX_LUMENS = 1000

# Bytes per BLE fragment (the conservative 20-byte ATT payload).
FRAGMENT_CAPACITY = 20


@dataclass(frozen=True)
class DysonMessage:
    """A reassembled logical message: ``[type][payload]``."""

    type: int
    payload: bytes


def fragment_message(
    type_: int,
    payload: bytes = b"",
    capacity: int = FRAGMENT_CAPACITY,
) -> list[bytes]:
    """Split a logical message into BLE fragments."""
    if capacity < 2:
        raise ValueError(f"fragment capacity must be at least 2, got {capacity}")
    logical = bytes([type_ & 0xFF]) + bytes(payload)
    per_fragment = capacity - 1
    total = max(1, math.ceil(len(logical) / per_fragment))
    if total > 128:
        raise ValueError(
            f"message too long to fragment: {len(logical)} bytes needs {total} fragments"
        )
    fragments: list[bytes] = []
    for index in range(total):
        chunk = logical[index * per_fragment : (index + 1) * per_fragment]
        header = 0x80 | (total - 1) if index == 0 else index & 0x7F
        fragments.append(bytes([header]) + chunk)
    return fragments


class MessageAssembler:
    """Reassembles logical messages from notification fragments.

    Tolerates the quirks seen on real stacks: a new first fragment restarts
    the buffer, an exact repeat of the most recent continuation fragment is
    ignored, and an out-of-sequence continuation drops the partial message.
    """

    def __init__(self) -> None:
        self._fragments: list[bytes] = []
        self._type = -1
        self._expected = 0
        self._received = 0
        self._last_fragment: bytes | None = None

    def push(self, fragment: bytes) -> DysonMessage | None:
        """Feed one notification fragment; returns a message when complete."""
        if len(fragment) == 0:
            return None
        header = fragment[0]
        if (header & 0x80) != 0:
            if len(fragment) < 2:
                self.reset()
                return None
            self.reset()
            self._type = fragment[1]
            self._expected = (header & 0x7F) + 1
            self._received = 1
            self._fragments = [bytes(fragment[2:])]
            self._last_fragment = bytes(fragment)
        else:
            if self._expected == 0:
                return None
            index = header & 0x7F
            if (
                self._last_fragment is not None
                and index == self._received - 1
                and bytes(fragment) == self._last_fragment
            ):
                return None
            if index != self._received:
                self.reset()
                return None
            self._received += 1
            self._fragments.append(bytes(fragment[1:]))
            self._last_fragment = bytes(fragment)

        if self._received == self._expected:
            message = DysonMessage(self._type, b"".join(self._fragments))
            self.reset()
            return message
        return None

    def reset(self) -> None:
        """Drop any partial message."""
        self._fragments = []
        self._type = -1
        self._expected = 0
        self._received = 0
        self._last_fragment = None


def build_attribute_read(attribute: int) -> list[bytes]:
    """Ask the lamp for an attribute value; the lamp answers with ``0x91``."""
    body = attribute.to_bytes(2, "little")
    return fragment_message(MsgType.ATTRIBUTE_GET, body)


def build_attribute_write(attribute: int, value: bytes) -> list[bytes]:
    """Write an attribute: ``attribute(2) || length(2) || value``, framed."""
    header = attribute.to_bytes(2, "little") + len(value).to_bytes(2, "little")
    return fragment_message(MsgType.ATTRIBUTE_SET, header + bytes(value))


def build_attribute_subscribe(attribute: int) -> list[bytes]:
    """Subscribe to attribute reports: ``attribute(2) || 0x00``, framed."""
    body = attribute.to_bytes(2, "little") + b"\x00"
    return fragment_message(MsgType.ATTRIBUTE_SUBSCRIBE, body)


def build_daylight_write(on: bool) -> list[bytes]:
    """Switch daylight tracking on or off (attribute ``0x2013``)."""
    return build_attribute_write(ATTR_DAYLIGHT, bytes([1 if on else 0]))


def build_preset_write(preset: Preset, on: bool) -> list[bytes]:
    """Activate or clear one of the three presets."""
    return build_attribute_write(PRESETS[preset], bytes([1 if on else 0]))


def build_clock_write(when: datetime | int | float | None = None) -> list[bytes]:
    """Tell the lamp the current time (unix seconds, uint32 LE)."""
    if when is None:
        seconds = time.time()
    elif isinstance(when, datetime):
        seconds = when.timestamp()
    else:
        seconds = when
    value = math.floor(seconds) & 0xFFFFFFFF
    return fragment_message(MsgType.SET_CLOCK, value.to_bytes(4, "little"))


@dataclass(frozen=True)
class AttributeMessage:
    """Decoded notification or reply from the attribute channel."""

    kind: str
    attribute: int = 0
    status: int = 0
    value: bytes = b""
    payload: bytes = b""


def parse_attribute_message(message: DysonMessage) -> AttributeMessage | None:
    """Decode a reassembled attribute-channel message.

    Note ``0x91`` (reply to a read) carries a status byte between the
    attribute id and the length, while ``0x97`` (pushed report) does not.
    """
    msg_type = message.type
    payload = message.payload
    if msg_type == MsgType.ATTRIBUTE_VALUE:
        if len(payload) < 5:
            return None
        attribute = int.from_bytes(payload[0:2], "little")
        status = payload[2]
        length = int.from_bytes(payload[3:5], "little")
        value = payload[5 : 5 + length]
        return AttributeMessage("value", attribute=attribute, status=status, value=value)
    if msg_type == MsgType.ATTRIBUTE_REPORT:
        if len(payload) < 4:
            return None
        attribute = int.from_bytes(payload[0:2], "little")
        length = int.from_bytes(payload[2:4], "little")
        return AttributeMessage("report", attribute=attribute, value=payload[4 : 4 + length])
    if msg_type == MsgType.ATTRIBUTE_ACK:
        if len(payload) < 3:
            return None
        return AttributeMessage(
            "ack",
            attribute=int.from_bytes(payload[0:2], "little"),
            status=payload[2],
        )
    if msg_type == MsgType.SUBSCRIBE_ACK:
        if len(payload) < 2:
            return None
        return AttributeMessage("subscribed", attribute=int.from_bytes(payload[0:2], "little"))
    if msg_type == MsgType.CLOCK_ACK:
        return AttributeMessage("clock-ack", payload=bytes(payload))
    return None


@dataclass(frozen=True)
class ProductInfo:
    """Product and firmware info reported by the lamp."""

    product_type: str
    firmware: str


_PRODUCT_TEXT_RE = re.compile(r"^([A-Z]{2})(\d+)$")


def parse_product_info(payload: bytes) -> ProductInfo | None:
    """Parse the answer to ``REQUEST_PRODUCT_INFO``."""
    if len(payload) < 8:
        return None
    text = payload[4:].decode("latin1").split("\x00", 1)[0]
    match = _PRODUCT_TEXT_RE.match(text)
    if match is None:
        return None
    product_type = str(int(match.group(2)))
    build = int.from_bytes(payload[2:4], "little")
    firmware = (
        f"{product_type.zfill(4)}{match.group(1)}.00.{payload[0]:02d}.{payload[1]:03d}.{build:04d}"
    )
    return ProductInfo(product_type=product_type, firmware=firmware)


def clamp(value: float, minimum: float, maximum: float) -> float:
    """Clamp ``value`` to the inclusive range."""
    return min(maximum, max(minimum, value))


def _js_round(value: float) -> int:
    """Round half up like JavaScript Math.round (non-negative inputs)."""
    return math.floor(value + 0.5)


def percent_to_lumens(percent: float) -> int:
    """Bridge-level brightness (0-100 %) to the lamp's lumen range (100-1000 lm)."""
    clamped = clamp(percent, 0, 100)
    return _js_round(MIN_LUMENS + (clamped / 100) * (MAX_LUMENS - MIN_LUMENS))


def lumens_to_percent(lumens: float) -> int:
    """The lamp's lumen reading back to a 0-100 % level."""
    clamped = clamp(lumens, MIN_LUMENS, MAX_LUMENS)
    return _js_round(((clamped - MIN_LUMENS) / (MAX_LUMENS - MIN_LUMENS)) * 100)


def clamp_kelvin(kelvin: float) -> int:
    """Clamp and round a colour temperature to what the lamp accepts."""
    return int(clamp(_js_round(kelvin), MIN_KELVIN, MAX_KELVIN))


def read_kelvin(raw: bytes) -> int | None:
    """Decode a uint16 LE colour temperature reading."""
    if len(raw) < 2:
        return None
    return clamp_kelvin(int.from_bytes(raw[0:2], "little"))


def read_lumens(raw: bytes) -> int | None:
    """Decode a uint16 LE brightness reading in lumens."""
    if len(raw) < 2:
        return None
    return int(clamp(int.from_bytes(raw[0:2], "little"), MIN_LUMENS, MAX_LUMENS))


def encode_kelvin(kelvin: float) -> bytes:
    """Encode a colour temperature for the lamp."""
    return clamp_kelvin(kelvin).to_bytes(2, "little")


def encode_lumens(lumens: float) -> bytes:
    """Encode brightness in lumens for the lamp."""
    return _js_round(clamp(lumens, MIN_LUMENS, MAX_LUMENS)).to_bytes(2, "little")


# Mirror the lamp's 2700-6500 K range in Matter mired units.
MIN_MIREDS = math.ceil(1_000_000 / MAX_KELVIN)  # 154
MAX_MIREDS = math.floor(1_000_000 / MIN_KELVIN)  # 370
