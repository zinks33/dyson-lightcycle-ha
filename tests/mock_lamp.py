"""In-process simulated Lightcycle Morph lamp speaking the real wire protocol.

It implements the same ``LampTransport`` contract as a real BLE transport, so
the session layer can be developed and tested without hardware. It also
exposes physical-button helpers and fault-injection switches for tests.
"""

import asyncio
import hmac
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from custom_components.dyson_lightcycle.lib.crypto import (
    derive_aes_key,
    parse_ltk,
    seal_block,
    unseal_block,
    uuid_to_bytes,
)
from custom_components.dyson_lightcycle.lib.errors import LampConnectionError
from custom_components.dyson_lightcycle.lib.protocol import (
    ATTR_DAYLIGHT,
    CHAR_AUTH,
    CHAR_AUTO_BRIGHTNESS,
    CHAR_BRIGHTNESS_LM,
    CHAR_BRIGHTNESS_PCT,
    CHAR_COLOR_TEMP,
    CHAR_MOVEMENT,
    CHAR_POWER,
    CHAR_RSSI,
    CHAR_WRITE_ATTR,
    MAX_LUMENS,
    MIN_LUMENS,
    PRESETS,
    DysonMessage,
    MessageAssembler,
    MsgType,
    clamp,
    clamp_kelvin,
    encode_kelvin,
    encode_lumens,
    fragment_message,
    percent_to_lumens,
    preset_for_attribute,
)

DEMO_LTK = "00112233445566778899aabbccddeeff"
DEMO_ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"

_PRODUCT_INFO_PAYLOAD = b"\x05\x11\x02\x00PF000552\x00\x00\x00\x00"

_INITIAL_ALIASES = {
    "autoBrightness": "auto_brightness",
}


@dataclass
class MockLampPhysicalState:
    """The simulated lamp's own state (brightness is kept in lumens here)."""

    on: bool = False
    lumens: int = 1000
    kelvin: int = 2700
    daylight: bool = False
    auto_brightness: bool = False
    movement: bool = False
    preset: str = "none"

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class MockWriteRecord:
    """One write the client made, in order, for pacing assertions."""

    uuid: str
    data: bytes
    response: bool
    at: float


class MockLamp:
    """A simulated lamp implementing the BLE transport contract."""

    def __init__(
        self,
        ltk: str = DEMO_LTK,
        account_id: str = DEMO_ACCOUNT_ID,
        *,
        name: str = "mock-lightcycle",
        latency_ms: float = 1.0,
        drop_state_writes: int = 0,
        fail_connects: int = 0,
        initial: Mapping[str, Any] | None = None,
        silent_auth: bool = False,
        tamper_reply_b: bool = False,
        disconnect_during_connect: bool = False,
        accept_writes_when_disconnected: bool = False,
        lose_auth_fragment: int | None = None,
    ) -> None:
        self._name = name
        self._key = derive_aes_key(parse_ltk(ltk))
        self._account_bytes = uuid_to_bytes(account_id)
        self._latency = max(0.0, latency_ms / 1000.0)
        self._drop_state_writes = drop_state_writes
        self._fail_connects = fail_connects
        self._silent_auth = silent_auth
        self._tamper_reply_b = tamper_reply_b
        self._disconnect_during_connect = disconnect_during_connect
        self._accept_writes_when_disconnected = accept_writes_when_disconnected
        # 1-based index of a client auth write fragment to lose; mutable in tests.
        self.lose_auth_fragment = lose_auth_fragment
        self._auth_write_fragments = 0
        self._physical = MockLampPhysicalState()
        if initial:
            self._apply_physical_patch(initial)

        self._characteristics: dict[str, frozenset[str]] = {
            CHAR_AUTH: frozenset({"write-without-response", "notify"}),
            CHAR_RSSI: frozenset({"read", "notify"}),
            CHAR_WRITE_ATTR: frozenset({"write-without-response", "notify"}),
            CHAR_BRIGHTNESS_PCT: frozenset({"read", "notify"}),
        }
        for uuid in (
            CHAR_COLOR_TEMP,
            CHAR_POWER,
            CHAR_AUTO_BRIGHTNESS,
            CHAR_MOVEMENT,
            CHAR_BRIGHTNESS_LM,
        ):
            # CD06/CF06 advertise write-without-response only on the light controls.
            self._characteristics[uuid] = frozenset({"read", "write-without-response", "notify"})

        self._subscriptions: dict[str, Callable[[bytes], None]] = {}
        self._attr_subscriptions: set[int] = set()
        self._disconnected_listeners: set[Callable[[], None]] = set()
        self._notify_handles: set[asyncio.Handle] = set()
        self._auth_assembler = MessageAssembler()
        self._attr_assembler = MessageAssembler()
        self._connected = False
        self._authenticated = False
        self._product_info_requested = False
        self._pending_challenge: bytes | None = None

        # Every write the client made, in order (used by tests to check pacing).
        self.writes: list[MockWriteRecord] = []
        # Value of the last clock write (unix seconds), if any.
        self.clock: int | None = None
        # Number of connect() calls made, including failed ones.
        self.connect_count = 0

    # ------------------------------------------------------------------ properties

    @property
    def address(self) -> str:
        return self._name

    @property
    def name(self) -> str:
        return self._name

    @property
    def state(self) -> MockLampPhysicalState:
        """Snapshot of what the simulated lamp currently holds."""
        return replace(self._physical)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    # ------------------------------------------------------------------ transport

    async def connect(self) -> None:
        self.connect_count += 1
        await self._delay()
        if self._fail_connects > 0:
            self._fail_connects -= 1
            raise LampConnectionError("mock: connection attempt failed")
        if self._connected:
            raise LampConnectionError("mock: already connected")
        if self._disconnect_during_connect:
            # A stale link-loss callback from an internal connect retry.
            for listener in list(self._disconnected_listeners):
                listener()
        self._connected = True
        self._authenticated = False
        self._product_info_requested = False
        self._pending_challenge = None
        self._auth_write_fragments = 0
        self._auth_assembler.reset()
        self._attr_assembler.reset()
        self._attr_subscriptions.clear()
        self._subscriptions.clear()

    async def disconnect(self) -> None:
        self._reset_link()
        await self._delay()

    async def discover_characteristics(self) -> dict[str, frozenset[str]]:
        self._require_connected()
        await self._delay()
        return dict(self._characteristics)

    async def read(self, uuid: str) -> bytes:
        self._require_connected()
        await self._delay()
        self._require_connected()
        properties = self._characteristics.get(uuid)
        if properties is None or "read" not in properties:
            raise LampConnectionError(f"mock: characteristic {uuid} is not readable")
        if not self._authenticated and uuid != CHAR_RSSI:
            raise LampConnectionError("mock: Operation Not Authorized")
        if uuid == CHAR_RSSI:
            return bytes([(-54) & 0xFF])
        if uuid == CHAR_POWER:
            return bytes([1 if self._physical.on else 0])
        if uuid == CHAR_BRIGHTNESS_LM:
            if not self._physical.on:
                return b"\x00\x00"  # the real lamp reports 0 lm while off
            return encode_lumens(self._physical.lumens)
        if uuid == CHAR_BRIGHTNESS_PCT:
            return bytes([round((self._physical.lumens / MAX_LUMENS) * 100) & 0xFF])
        if uuid == CHAR_COLOR_TEMP:
            return encode_kelvin(self._physical.kelvin)
        if uuid == CHAR_AUTO_BRIGHTNESS:
            return bytes([1 if self._physical.auto_brightness else 0])
        if uuid == CHAR_MOVEMENT:
            return bytes([1 if self._physical.movement else 0])
        raise LampConnectionError(f"mock: unexpected read of {uuid}")

    async def write(self, uuid: str, data: bytes, response: bool) -> None:
        if not self._connected:
            if not self._accept_writes_when_disconnected:
                self._require_connected()
            await self._delay()
            self._record_write(uuid, data, response)
            return
        properties = self._characteristics.get(uuid)
        needed = "write" if response else "write-without-response"
        if properties is None or needed not in properties:
            mode = "with-response" if response else "without-response"
            raise LampConnectionError(f"mock: characteristic {uuid} does not support {mode} writes")
        await self._delay()
        self._record_write(uuid, data, response)
        if not self._connected:
            if self._accept_writes_when_disconnected:
                return
            raise LampConnectionError("mock: disconnected")
        if uuid == CHAR_AUTH:
            self._auth_write_fragments += 1
            if self._auth_write_fragments == self.lose_auth_fragment:
                return  # lost in flight; the lamp never sees this fragment
            self._on_auth_fragment(bytes(data))
        elif uuid == CHAR_WRITE_ATTR:
            if not self._authenticated:
                raise LampConnectionError("mock: Operation Not Authorized")
            self._on_attribute_fragment(bytes(data))
        else:
            if not self._authenticated:
                raise LampConnectionError("mock: Operation Not Authorized")
            self._on_state_write(uuid, bytes(data))

    def _record_write(self, uuid: str, data: bytes, response: bool) -> None:
        loop = asyncio.get_running_loop()
        self.writes.append(MockWriteRecord(uuid, bytes(data), response, loop.time()))

    async def subscribe(self, uuid: str, callback: Callable[[bytes], None]) -> None:
        self._require_connected()
        properties = self._characteristics.get(uuid)
        if properties is None or "notify" not in properties:
            raise LampConnectionError(f"mock: characteristic {uuid} does not notify")
        if not self._authenticated and uuid != CHAR_AUTH and uuid != CHAR_RSSI:
            raise LampConnectionError("mock: Operation Not Authorized")
        await self._delay()
        self._require_connected()
        self._subscriptions[uuid] = callback

    def on_disconnected(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._disconnected_listeners.add(callback)

        def unsubscribe() -> None:
            self._disconnected_listeners.discard(callback)

        return unsubscribe

    # ------------------------------------------------------------------ test/demo helpers

    def simulate_disconnect(self) -> None:
        """Simulate a sudden link loss (lamp unplugged or out of range)."""
        if not self._connected:
            return
        self._reset_link()
        for listener in list(self._disconnected_listeners):
            listener()

    def override_state(self, patch: Mapping[str, Any]) -> None:
        """Change internal state without notifying (tests the polling backstop)."""
        self._apply_physical_patch(patch)

    def press_power(self, on: bool) -> None:
        """Simulate someone using the power button on the lamp itself."""
        self._physical.on = on
        self._notify_value(CHAR_POWER, bytes([1 if on else 0]))

    def press_brightness(self, percent: float) -> None:
        """Simulate using the brightness dial on the lamp itself."""
        lumens = percent_to_lumens(percent)
        self._physical.lumens = lumens
        self._exit_daylight()
        self._notify_value(CHAR_BRIGHTNESS_LM, encode_lumens(lumens))

    def press_kelvin(self, kelvin: int) -> None:
        """Simulate changing colour temperature on the lamp itself."""
        self._physical.kelvin = clamp_kelvin(kelvin)
        self._exit_daylight()
        self._notify_value(CHAR_COLOR_TEMP, encode_kelvin(self._physical.kelvin))

    def press_daylight(self, on: bool) -> None:
        """Simulate toggling daylight tracking on the lamp itself."""
        self._physical.daylight = on
        self._report_attribute(ATTR_DAYLIGHT, bytes([1 if on else 0]))

    def press_auto_brightness(self, on: bool) -> None:
        """Simulate toggling the Auto button on the lamp itself."""
        self._physical.auto_brightness = on
        self._notify_value(CHAR_AUTO_BRIGHTNESS, bytes([1 if on else 0]))

    def press_movement(self, on: bool) -> None:
        """Simulate toggling the movement button on the lamp itself."""
        self._physical.movement = on
        self._notify_value(CHAR_MOVEMENT, bytes([1 if on else 0]))

    # ------------------------------------------------------------------ internals

    def _apply_physical_patch(self, patch: Mapping[str, Any]) -> None:
        for raw_key, value in patch.items():
            key = _INITIAL_ALIASES.get(raw_key, raw_key)
            if not hasattr(self._physical, key):
                raise ValueError(f"unknown mock lamp state field: {raw_key}")
            setattr(self._physical, key, value)

    def _reset_link(self) -> None:
        self._connected = False
        self._product_info_requested = False
        self._authenticated = False
        self._pending_challenge = None
        self._auth_write_fragments = 0
        self._subscriptions.clear()
        self._attr_subscriptions.clear()
        self._auth_assembler.reset()
        self._attr_assembler.reset()
        self._cancel_pending_notifications()

    def _cancel_pending_notifications(self) -> None:
        for handle in list(self._notify_handles):
            handle.cancel()
        self._notify_handles.clear()

    def _require_connected(self) -> None:
        if not self._connected:
            raise LampConnectionError("mock: not connected")

    async def _delay(self) -> None:
        if self._latency <= 0:
            return
        await asyncio.sleep(self._latency)

    def _notify(self, uuid: str, data: bytes) -> None:
        listener = self._subscriptions.get(uuid)
        if listener is None:
            return
        loop = asyncio.get_running_loop()

        def deliver() -> None:
            self._notify_handles.discard(handle)
            if self._connected and self._subscriptions.get(uuid) is listener:
                listener(bytes(data))

        if self._latency <= 0:
            handle = loop.call_soon(deliver)
        else:
            handle = loop.call_later(self._latency, deliver)
        self._notify_handles.add(handle)

    def _notify_message(self, uuid: str, msg_type: int, payload: bytes = b"") -> None:
        for fragment in fragment_message(msg_type, payload):
            self._notify(uuid, fragment)

    def _notify_value(self, uuid: str, data: bytes) -> None:
        self._notify(uuid, data)

    def _on_auth_fragment(self, fragment: bytes) -> None:
        message = self._auth_assembler.push(fragment)
        if message is not None:
            self._on_auth_message(message)

    def _on_auth_message(self, message: DysonMessage) -> None:
        msg_type = message.type
        payload = message.payload
        if msg_type == MsgType.REQUEST_PRODUCT_INFO:
            self._product_info_requested = True
            self._notify_message(CHAR_AUTH, MsgType.PRODUCT_INFO, _PRODUCT_INFO_PAYLOAD)
        elif msg_type == MsgType.REAUTH_PAYLOAD_A:
            self._on_reauth_a(payload)
        elif msg_type == MsgType.REAUTH_PAYLOAD_C:
            self._on_reauth_c(payload)

    def _on_reauth_a(self, payload: bytes) -> None:
        # account GUID (16) || 00 00 || sealed nonce (64)
        if self._silent_auth or not self._product_info_requested or len(payload) != 16 + 2 + 64:
            return
        if payload[:16] != self._account_bytes:
            return  # the lamp only answers the account that owns it
        nonce = unseal_block(self._key, payload[18:])
        if nonce is None or len(nonce) != 16:
            return  # wrong LTK: the lamp stays silent
        challenge = os.urandom(16)
        reply = b"\x00\x00" + seal_block(self._key, nonce + challenge)
        if self._tamper_reply_b:
            reply = reply[:-1] + bytes([reply[-1] ^ 0x01])
        self._pending_challenge = challenge
        self._notify_message(CHAR_AUTH, MsgType.REAUTH_PAYLOAD_B, reply)

    def _on_reauth_c(self, payload: bytes) -> None:
        # 00 00 || sealed challenge (64)
        if len(payload) != 2 + 64 or self._pending_challenge is None:
            return
        echoed = unseal_block(self._key, payload[2:])
        if echoed is None or not hmac.compare_digest(echoed, self._pending_challenge):
            return
        self._pending_challenge = None
        self._authenticated = True
        self._notify_message(CHAR_AUTH, MsgType.CONNECTION_ESTABLISHED, b"")

    def _on_attribute_fragment(self, fragment: bytes) -> None:
        message = self._attr_assembler.push(fragment)
        if message is not None:
            self._on_attribute_message(message)

    def _on_attribute_message(self, message: DysonMessage) -> None:
        msg_type = message.type
        payload = message.payload
        if msg_type == MsgType.ATTRIBUTE_GET:
            if len(payload) < 2:
                return
            attribute = int.from_bytes(payload[0:2], "little")
            self._reply_attribute_value(attribute)
        elif msg_type == MsgType.ATTRIBUTE_SET:
            if len(payload) < 4:
                return
            attribute = int.from_bytes(payload[0:2], "little")
            length = int.from_bytes(payload[2:4], "little")
            value = payload[4 : 4 + length]
            status = 0x00 if self._set_attribute(attribute, value) else 0x01
            body = attribute.to_bytes(2, "little") + bytes([status])
            self._notify_message(CHAR_WRITE_ATTR, MsgType.ATTRIBUTE_ACK, body)
        elif msg_type == MsgType.ATTRIBUTE_SUBSCRIBE:
            if len(payload) < 2:
                return
            attribute = int.from_bytes(payload[0:2], "little")
            self._attr_subscriptions.add(attribute)
            body = attribute.to_bytes(2, "little")
            self._notify_message(CHAR_WRITE_ATTR, MsgType.SUBSCRIBE_ACK, body)
            # The real lamp pushes a report for every subscribed attribute shortly after.
            value = self._attribute_value(attribute)
            if value is not None:
                self._report_attribute(attribute, value)
        elif msg_type == MsgType.SET_CLOCK:
            if len(payload) >= 4:
                self.clock = int.from_bytes(payload[0:4], "little")
            self._notify_message(CHAR_WRITE_ATTR, MsgType.CLOCK_ACK, b"\x00\x00")

    def _reply_attribute_value(self, attribute: int) -> None:
        value = self._attribute_value(attribute)
        status = 0x00 if value is not None else 0x01
        raw_value = value if value is not None else b""
        body = (
            attribute.to_bytes(2, "little")
            + bytes([status])
            + len(raw_value).to_bytes(2, "little")
            + raw_value
        )
        self._notify_message(CHAR_WRITE_ATTR, MsgType.ATTRIBUTE_VALUE, body)

    def _report_attribute(self, attribute: int, value: bytes) -> None:
        if attribute not in self._attr_subscriptions:
            return
        body = attribute.to_bytes(2, "little") + len(value).to_bytes(2, "little") + value
        self._notify_message(CHAR_WRITE_ATTR, MsgType.ATTRIBUTE_REPORT, body)

    def _attribute_value(self, attribute: int) -> bytes | None:
        if attribute == ATTR_DAYLIGHT:
            return bytes([1 if self._physical.daylight else 0])
        preset = preset_for_attribute(attribute)
        if preset is not None:
            return bytes([1 if self._physical.preset == preset else 0])
        return None

    def _set_attribute(self, attribute: int, value: bytes) -> bool:
        if len(value) < 1:
            return False
        on = value[0] != 0
        if attribute == ATTR_DAYLIGHT:
            self._physical.daylight = on
            self._report_attribute(ATTR_DAYLIGHT, bytes([1 if on else 0]))
            return True
        preset = preset_for_attribute(attribute)
        if preset is None:
            return False
        if on:
            previous = self._physical.preset
            if previous != "none" and previous != preset:
                self._report_attribute(PRESETS[previous], b"\x00")
            self._physical.preset = preset
            self._report_attribute(attribute, b"\x01")
        elif self._physical.preset == preset:
            self._physical.preset = "none"
            self._report_attribute(attribute, b"\x00")
        return True

    def _exit_daylight(self) -> None:
        if self._physical.daylight:
            self._physical.daylight = False
            self._report_attribute(ATTR_DAYLIGHT, b"\x00")

    def _on_state_write(self, uuid: str, data: bytes) -> None:
        if self._drop_state_writes > 0:
            self._drop_state_writes -= 1
            return  # write-without-response: a dropped write is invisible
        if uuid == CHAR_POWER:
            if len(data) < 1:
                return
            self._physical.on = data[0] != 0
            self._notify_value(CHAR_POWER, bytes([1 if self._physical.on else 0]))
        elif uuid == CHAR_BRIGHTNESS_LM:
            if len(data) < 2:
                return
            raw_lumens = int.from_bytes(data[0:2], "little")
            self._physical.lumens = int(clamp(raw_lumens, MIN_LUMENS, MAX_LUMENS))
            self._exit_daylight()
            self._notify_value(CHAR_BRIGHTNESS_LM, encode_lumens(self._physical.lumens))
        elif uuid == CHAR_COLOR_TEMP:
            if len(data) < 2:
                return
            self._physical.kelvin = clamp_kelvin(int.from_bytes(data[0:2], "little"))
            self._exit_daylight()
            self._notify_value(CHAR_COLOR_TEMP, encode_kelvin(self._physical.kelvin))
        elif uuid == CHAR_AUTO_BRIGHTNESS:
            if len(data) < 1:
                return
            self._physical.auto_brightness = data[0] != 0
            self._notify_value(
                CHAR_AUTO_BRIGHTNESS,
                bytes([1 if self._physical.auto_brightness else 0]),
            )
        elif uuid == CHAR_MOVEMENT:
            if len(data) < 1:
                return
            self._physical.movement = data[0] != 0
            self._notify_value(
                CHAR_MOVEMENT,
                bytes([1 if self._physical.movement else 0]),
            )
        else:
            raise LampConnectionError(f"mock: unexpected write to {uuid}")
