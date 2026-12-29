"""Tests for the simulated lamp's protocol, silence and fault injection."""

import asyncio
import os

import pytest

from custom_components.dyson_lightcycle.lib.crypto import (
    build_reauth_payload_a,
    build_reauth_payload_c,
    derive_aes_key,
    parse_ltk,
    parse_reauth_payload_b,
)
from custom_components.dyson_lightcycle.lib.errors import LampConnectionError
from custom_components.dyson_lightcycle.lib.protocol import (
    ATTR_DAYLIGHT,
    CHAR_AUTH,
    CHAR_BRIGHTNESS_LM,
    CHAR_POWER,
    CHAR_WRITE_ATTR,
    AttributeMessage,
    DysonMessage,
    MessageAssembler,
    MsgType,
    build_attribute_read,
    build_clock_write,
    build_daylight_write,
    fragment_message,
    parse_attribute_message,
)
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK, MockLamp


async def _wait_for(predicate, limit: float = 0.5, message: str = "condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    for _ in range(max(1, int(limit / 0.005) + 2)):
        if predicate():
            return
        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.005)
    if predicate():
        return
    raise AssertionError(f"Timed out waiting for {message}")


async def _raw_auth(
    lamp: MockLamp,
    *,
    ltk: str = DEMO_LTK,
    account_id: str = DEMO_ACCOUNT_ID,
    expect_success: bool = True,
) -> list[DysonMessage]:
    messages: list[DysonMessage] = []
    assembler = MessageAssembler()

    def on_auth(data: bytes) -> None:
        message = assembler.push(data)
        if message is not None:
            messages.append(message)

    await lamp.subscribe(CHAR_AUTH, on_auth)
    for fragment in fragment_message(MsgType.REQUEST_PRODUCT_INFO):
        await lamp.write(CHAR_AUTH, fragment, False)
    await _wait_for(
        lambda: any(m.type == MsgType.PRODUCT_INFO for m in messages),
        0.5,
        "product info",
    )
    key = derive_aes_key(parse_ltk(ltk))
    nonce = os.urandom(16)
    payload_a = build_reauth_payload_a(account_id, key, nonce)
    for fragment in fragment_message(MsgType.REAUTH_PAYLOAD_A, payload_a):
        await lamp.write(CHAR_AUTH, fragment, False)
    if not expect_success:
        await asyncio.sleep(0.05)
        return messages
    await _wait_for(
        lambda: any(m.type == MsgType.REAUTH_PAYLOAD_B for m in messages),
        0.5,
        "reply B",
    )
    message_b = next(m for m in messages if m.type == MsgType.REAUTH_PAYLOAD_B)
    challenge = parse_reauth_payload_b(key, message_b.payload, nonce)
    payload_c = build_reauth_payload_c(key, challenge)
    for fragment in fragment_message(MsgType.REAUTH_PAYLOAD_C, payload_c):
        await lamp.write(CHAR_AUTH, fragment, False)
    await _wait_for(
        lambda: any(m.type == MsgType.CONNECTION_ESTABLISHED for m in messages),
        0.5,
        "connection established",
    )
    return messages


async def _assert_silent_handshake(
    lamp: MockLamp, *, ltk: str = DEMO_LTK, account_id: str = DEMO_ACCOUNT_ID
) -> None:
    await lamp.connect()
    try:
        messages = await _raw_auth(lamp, ltk=ltk, account_id=account_id, expect_success=False)
        assert not any(m.type == MsgType.REAUTH_PAYLOAD_B for m in messages)
        assert not any(m.type == MsgType.CONNECTION_ESTABLISHED for m in messages)
        assert lamp.is_authenticated is False
    finally:
        await lamp.disconnect()


class TestMockLampWireProtocol:
    async def test_speaks_handshake_product_info_clock_and_attributes(self):
        lamp = MockLamp()
        await lamp.connect()
        try:
            await _raw_auth(lamp)
            assert lamp.is_authenticated is True

            messages: list[AttributeMessage] = []
            assembler = MessageAssembler()

            def on_attribute(data: bytes) -> None:
                message = assembler.push(data)
                if message is not None:
                    parsed = parse_attribute_message(message)
                    if parsed is not None:
                        messages.append(parsed)

            await lamp.subscribe(CHAR_WRITE_ATTR, on_attribute)
            for fragment in build_clock_write(1_700_000_000):
                await lamp.write(CHAR_WRITE_ATTR, fragment, False)
            await _wait_for(lambda: lamp.clock == 1_700_000_000, 0.5, "clock write")
            await _wait_for(
                lambda: any(m.kind == "clock-ack" for m in messages),
                0.5,
                "clock ack",
            )

            for fragment in build_attribute_read(ATTR_DAYLIGHT):
                await lamp.write(CHAR_WRITE_ATTR, fragment, False)
            await _wait_for(
                lambda: any(m.kind == "value" and m.attribute == ATTR_DAYLIGHT for m in messages),
                0.5,
                "daylight read",
            )
            read = next(m for m in messages if m.kind == "value" and m.attribute == ATTR_DAYLIGHT)
            assert read.status == 0
            assert read.value == b"\x00"

            for fragment in build_daylight_write(True):
                await lamp.write(CHAR_WRITE_ATTR, fragment, False)
            await _wait_for(lambda: lamp.state.daylight is True, 0.5, "daylight")
            await _wait_for(
                lambda: any(m.kind == "ack" and m.attribute == ATTR_DAYLIGHT for m in messages),
                0.5,
                "daylight ack",
            )
        finally:
            await lamp.disconnect()

    async def test_no_notifications_until_a_characteristic_is_subscribed(self):
        lamp = MockLamp()
        await lamp.connect()
        try:
            await _raw_auth(lamp)
            values: list[bytes] = []
            lamp.press_power(True)
            await asyncio.sleep(0.02)
            assert values == []

            await lamp.subscribe(CHAR_POWER, values.append)
            lamp.press_power(False)
            await _wait_for(lambda: len(values) >= 1, 0.5, "power notification")
            assert values == [b"\x00"]
        finally:
            await lamp.disconnect()

    async def test_subscribing_state_before_authentication_is_rejected(self):
        lamp = MockLamp()
        await lamp.connect()
        try:
            with pytest.raises(LampConnectionError, match="Not Authorized"):
                await lamp.subscribe(CHAR_POWER, lambda _data: None)
            with pytest.raises(LampConnectionError, match="Not Authorized"):
                await lamp.read(CHAR_POWER)
        finally:
            await lamp.disconnect()


class TestMockLampFaults:
    async def test_wrong_key_silence(self):
        await _assert_silent_handshake(MockLamp(), ltk="ffffffffffffffffffffffffffffffff")

    async def test_wrong_account_silence(self):
        await _assert_silent_handshake(
            MockLamp(),
            account_id="00000000-0000-4000-8000-000000000002",
        )

    async def test_silent_auth_option_with_correct_key(self):
        await _assert_silent_handshake(MockLamp(silent_auth=True))

    async def test_tampered_reply_b_fails_hmac(self):
        lamp = MockLamp(tamper_reply_b=True, latency_ms=0)
        await lamp.connect()
        try:
            messages: list[DysonMessage] = []
            assembler = MessageAssembler()

            def on_auth(data: bytes) -> None:
                message = assembler.push(data)
                if message is not None:
                    messages.append(message)

            await lamp.subscribe(CHAR_AUTH, on_auth)
            for fragment in fragment_message(MsgType.REQUEST_PRODUCT_INFO):
                await lamp.write(CHAR_AUTH, fragment, False)
            await _wait_for(
                lambda: any(m.type == MsgType.PRODUCT_INFO for m in messages),
                0.5,
                "product info",
            )
            key = derive_aes_key(parse_ltk(DEMO_LTK))
            nonce = os.urandom(16)
            payload_a = build_reauth_payload_a(DEMO_ACCOUNT_ID, key, nonce)
            for fragment in fragment_message(MsgType.REAUTH_PAYLOAD_A, payload_a):
                await lamp.write(CHAR_AUTH, fragment, False)
            await _wait_for(
                lambda: any(m.type == MsgType.REAUTH_PAYLOAD_B for m in messages),
                0.5,
                "reply B",
            )
            message_b = next(m for m in messages if m.type == MsgType.REAUTH_PAYLOAD_B)
            with pytest.raises(ValueError, match="HMAC"):
                parse_reauth_payload_b(key, message_b.payload, nonce)
        finally:
            await lamp.disconnect()

    async def test_fail_connects_injection(self):
        lamp = MockLamp(fail_connects=2, latency_ms=0)
        with pytest.raises(LampConnectionError):
            await lamp.connect()
        with pytest.raises(LampConnectionError):
            await lamp.connect()
        await lamp.connect()
        assert lamp.is_connected is True
        await lamp.disconnect()

    async def test_drop_state_writes_injection(self):
        lamp = MockLamp(drop_state_writes=1)
        await lamp.connect()
        try:
            await _raw_auth(lamp)
            await lamp.write(CHAR_POWER, b"\x01", False)
            assert lamp.state.on is False
            await lamp.write(CHAR_POWER, b"\x01", False)
            assert lamp.state.on is True
        finally:
            await lamp.disconnect()

    async def test_simulate_disconnect_notifies_transport_listener(self):
        lamp = MockLamp()
        await lamp.connect()
        notifications = 0

        def on_disconnect() -> None:
            nonlocal notifications
            notifications += 1

        unsubscribe = lamp.on_disconnected(on_disconnect)
        lamp.simulate_disconnect()
        assert notifications == 1
        assert lamp.is_connected is False
        lamp.simulate_disconnect()
        assert notifications == 1
        unsubscribe()
        await lamp.disconnect()

    async def test_disconnect_during_connect_then_succeeds(self):
        lamp = MockLamp(disconnect_during_connect=True, latency_ms=0)
        notifications = 0

        def on_disconnect() -> None:
            nonlocal notifications
            notifications += 1

        lamp.on_disconnected(on_disconnect)
        await lamp.connect()
        assert notifications == 1
        assert lamp.is_connected is True
        await lamp.disconnect()

    async def test_accept_writes_when_disconnected_silently(self):
        lamp = MockLamp(accept_writes_when_disconnected=True, latency_ms=0)
        await lamp.write(CHAR_POWER, b"\x01", False)
        assert lamp.is_connected is False
        assert lamp.state.on is False
        assert len(lamp.writes) == 1
        assert lamp.writes[0].data == b"\x01"

    async def test_lose_nth_auth_write_fragment(self):
        lamp = MockLamp(lose_auth_fragment=1)
        await lamp.connect()
        try:
            messages: list[DysonMessage] = []
            assembler = MessageAssembler()

            def on_auth(data: bytes) -> None:
                message = assembler.push(data)
                if message is not None:
                    messages.append(message)

            await lamp.subscribe(CHAR_AUTH, on_auth)
            request = fragment_message(MsgType.REQUEST_PRODUCT_INFO)[0]
            await lamp.write(CHAR_AUTH, request, False)
            await asyncio.sleep(0.02)
            assert messages == []

            lamp.lose_auth_fragment = None
            await lamp.write(CHAR_AUTH, request, False)
            await _wait_for(
                lambda: any(m.type == MsgType.PRODUCT_INFO for m in messages),
                0.5,
                "product info after clearing fragment loss",
            )
        finally:
            await lamp.disconnect()

    async def test_reads_zero_lumens_while_off(self):
        lamp = MockLamp()
        await lamp.connect()
        try:
            await _raw_auth(lamp)
            assert await lamp.read(CHAR_BRIGHTNESS_LM) == b"\x00\x00"
            await lamp.write(CHAR_POWER, b"\x01", False)
            await _wait_for(lambda: lamp.state.on is True, 0.5, "power on")
            assert await lamp.read(CHAR_BRIGHTNESS_LM) == b"\xe8\x03"
        finally:
            await lamp.disconnect()
