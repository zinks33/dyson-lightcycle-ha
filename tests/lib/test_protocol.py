"""Tests for the wire protocol codecs (ported from protocol.test.ts)."""

import pytest

from custom_components.dyson_lightcycle.lib.protocol import (
    ATTR_DAYLIGHT,
    CHAR_AUTH,
    CHAR_BRIGHTNESS_LM,
    CHAR_POWER,
    CHAR_WRITE_ATTR,
    MAX_LUMENS,
    MAX_MIREDS,
    MIN_LUMENS,
    MIN_MIREDS,
    PRESETS,
    AttributeMessage,
    DysonMessage,
    MessageAssembler,
    MsgType,
    build_attribute_read,
    build_attribute_subscribe,
    build_attribute_write,
    build_clock_write,
    build_daylight_write,
    build_preset_write,
    clamp_kelvin,
    encode_kelvin,
    encode_lumens,
    fragment_message,
    lumens_to_percent,
    parse_attribute_message,
    parse_product_info,
    percent_to_lumens,
    preset_for_attribute,
    read_kelvin,
    read_lumens,
)


def _hex(value: str) -> str:
    return "".join(value.split()).lower()


def _from_hex(value: str) -> bytes:
    return bytes.fromhex("".join(value.split()))


def _roundtrip(msg_type: int, payload: bytes, capacity: int | None = None) -> DysonMessage | None:
    assembler = MessageAssembler()
    result: DysonMessage | None = None
    fragments = (
        fragment_message(msg_type, payload)
        if capacity is None
        else fragment_message(msg_type, payload, capacity)
    )
    for fragment in fragments:
        message = assembler.push(fragment)
        if message is not None:
            result = message
    return result


class TestUuids:
    def test_uses_dyson_2dd1_base_uuid(self):
        assert CHAR_AUTH == "2dd10011-1c37-452d-8979-d1b4a787d0a4"
        assert CHAR_WRITE_ATTR == "2dd10021-1c37-452d-8979-d1b4a787d0a4"
        assert CHAR_POWER == "2dd11005-1c37-452d-8979-d1b4a787d0a4"
        assert CHAR_BRIGHTNESS_LM == "2dd11009-1c37-452d-8979-d1b4a787d0a4"


class TestFragmentMessage:
    def test_short_message_is_one_fragment_with_0x80_header(self):
        fragments = fragment_message(MsgType.ATTRIBUTE_GET, _from_hex("1320"))
        assert len(fragments) == 1
        assert fragments[0].hex() == "80901320"

    def test_splits_large_messages_and_sets_continuation_indices(self):
        payload = bytes(range(82))
        fragments = fragment_message(0x06, payload)
        assert len(fragments) == 5
        assert len(fragments[0]) == 20
        assert fragments[0][0] == 0x80 | 4
        assert fragments[0][1] == 0x06
        for index in range(1, len(fragments)):
            assert fragments[index][0] == index
            assert len(fragments[index]) <= 20

    def test_roundtrips_through_assembler_for_many_payload_sizes(self):
        for size in (0, 1, 17, 18, 19, 20, 37, 38, 39, 64, 82, 180):
            payload = bytes((i * 7 + 3) & 0xFF for i in range(size))
            message = _roundtrip(0x42, payload)
            assert message is not None
            assert message.type == 0x42
            assert message.payload == payload

    def test_rejects_impossible_capacities_and_oversized_messages(self):
        with pytest.raises(ValueError, match="at least 2"):
            fragment_message(1, b"", 1)
        with pytest.raises(ValueError, match="too long"):
            fragment_message(1, bytes(3000))


class TestMessageAssembler:
    def test_ignores_stray_continuation_fragment(self):
        assembler = MessageAssembler()
        assert assembler.push(_from_hex("010203")) is None

    def test_restarts_on_new_first_fragment(self):
        assembler = MessageAssembler()
        assert assembler.push(_from_hex("810a")) is None
        message = assembler.push(_from_hex("8026"))
        assert message == DysonMessage(0x26, b"")

    def test_tolerates_exact_duplicate_of_last_accepted_fragment(self):
        assembler = MessageAssembler()
        fragments = fragment_message(0x07, bytes([0xAB]) * 40)
        assert len(fragments) == 3
        assert assembler.push(fragments[0]) is None
        assert assembler.push(fragments[1]) is None
        assert assembler.push(fragments[1]) is None  # duplicate continuation
        message = assembler.push(fragments[2])
        assert message is not None
        assert message.type == 0x07
        assert message.payload == bytes([0xAB]) * 40

    def test_drops_message_when_continuation_out_of_sequence(self):
        assembler = MessageAssembler()
        fragments = fragment_message(0x07, bytes([0xCD]) * 40)
        assert assembler.push(fragments[0]) is None
        assert assembler.push(fragments[2]) is None  # skipped index 1
        fresh = assembler.push(_from_hex("8026"))
        assert fresh is not None
        assert fresh.type == 0x26


class TestAttributeChannelBuilders:
    def test_encodes_documented_daylight_write_read_frames(self):
        assert b"".join(build_attribute_read(ATTR_DAYLIGHT)).hex() == "80901320"
        assert b"".join(build_daylight_write(True)).hex() == "80931320010001"
        assert b"".join(build_daylight_write(False)).hex() == "80931320010000"
        assert b"".join(build_attribute_subscribe(ATTR_DAYLIGHT)).hex() == "8096132000"

    def test_encodes_preset_writes(self):
        assert b"".join(build_preset_write("study", True)).hex() == "80931e20010001"
        assert b"".join(build_preset_write("relax", True)).hex() == "80931f20010001"
        assert b"".join(build_preset_write("precision", False)).hex() == "80932120010000"
        assert preset_for_attribute(PRESETS["precision"]) == "precision"
        assert preset_for_attribute(0x2013) is None

    def test_frames_write_whose_payload_does_not_fit_in_one_fragment(self):
        value = bytes([0x11]) * 8
        fragments = build_attribute_write(0x2003, value)
        assert len(fragments) == 1
        assert fragments[0].hex() == f"809303200800{'11' * 8}"

    def test_encodes_clock_write_as_unix_seconds_uint32_le(self):
        fragments = build_clock_write(1_700_000_000)
        assert len(fragments) == 1
        assert fragments[0][0] == 0x80
        assert fragments[0][1] == 0x80
        assert int.from_bytes(fragments[0][2:6], "little") == 1_700_000_000


class TestParseAttributeMessage:
    def test_decodes_0x91_value_reply_with_status_and_length(self):
        value = bytes([0x5A]) * 64
        payload = _from_hex("1320") + bytes([0x00]) + _from_hex("4000") + value
        parsed = parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_VALUE, payload))
        assert parsed == AttributeMessage("value", attribute=0x2013, status=0, value=value)

    def test_decodes_0x91_refusal_without_confusing_value_and_status(self):
        payload = _from_hex("0320000000")
        assert parse_attribute_message(
            DysonMessage(MsgType.ATTRIBUTE_VALUE, payload)
        ) == AttributeMessage("value", attribute=0x2003, status=0, value=b"")
        refused = _from_hex("0320010000")
        parsed = parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_VALUE, refused))
        assert parsed is not None
        assert parsed.kind == "value"
        assert parsed.status == 1

    def test_decodes_0x97_report_without_status_byte(self):
        parsed = parse_attribute_message(
            DysonMessage(MsgType.ATTRIBUTE_REPORT, _from_hex("1320010001"))
        )
        assert parsed == AttributeMessage("report", attribute=0x2013, value=bytes([0x01]))

    def test_decodes_ack_subscribed_and_clock_ack_messages(self):
        ack = parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_ACK, _from_hex("132000")))
        assert ack == AttributeMessage("ack", attribute=0x2013, status=0)
        refused_ack = parse_attribute_message(
            DysonMessage(MsgType.ATTRIBUTE_ACK, _from_hex("132001"))
        )
        assert refused_ack is not None
        assert refused_ack.kind == "ack"
        assert refused_ack.status == 1
        subscribed = parse_attribute_message(DysonMessage(MsgType.SUBSCRIBE_ACK, _from_hex("1320")))
        assert subscribed == AttributeMessage("subscribed", attribute=0x2013)
        clock_ack = parse_attribute_message(DysonMessage(MsgType.CLOCK_ACK, _from_hex("0000")))
        assert clock_ack == AttributeMessage("clock-ack", payload=_from_hex("0000"))

    def test_returns_none_for_truncated_or_unknown_messages(self):
        assert (
            parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_REPORT, _from_hex("13"))) is None
        )
        assert (
            parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_VALUE, _from_hex("1320")))
            is None
        )
        assert (
            parse_attribute_message(DysonMessage(MsgType.ATTRIBUTE_GET, _from_hex("1320"))) is None
        )


class TestProductInfo:
    def test_parses_cd06_product_info_frame(self):
        payload = _from_hex("05110200") + b"PF000552" + bytes(4)
        info = parse_product_info(payload)
        assert info is not None
        assert info.product_type == "552"
        assert info.firmware == "0552PF.00.05.017.0002"

    def test_rejects_too_short_or_unrecognised_payloads(self):
        assert parse_product_info(bytes([1, 2, 3])) is None
        assert parse_product_info(_from_hex("05110200") + b"garbage!") is None


class TestValueScaling:
    def test_maps_0_100_percent_onto_100_1000_lm(self):
        assert percent_to_lumens(0) == MIN_LUMENS
        assert percent_to_lumens(50) == 550
        assert percent_to_lumens(100) == MAX_LUMENS
        assert percent_to_lumens(150) == MAX_LUMENS
        assert percent_to_lumens(-5) == MIN_LUMENS

    def test_roundtrips_every_integer_percent(self):
        for percent in range(101):
            assert lumens_to_percent(percent_to_lumens(percent)) == percent

    def test_clamps_and_encodes_colour_temperature(self):
        assert clamp_kelvin(1000) == 2700
        assert clamp_kelvin(9000) == 6500
        assert clamp_kelvin(4123.6) == 4124
        assert read_kelvin(encode_kelvin(5000)) == 5000
        assert read_kelvin(bytes([1])) is None

    def test_encodes_and_clamps_lumens(self):
        assert read_lumens(encode_lumens(550)) == 550
        assert read_lumens(encode_lumens(5)) == MIN_LUMENS
        assert read_lumens(encode_lumens(5000)) == MAX_LUMENS
        assert read_lumens(bytes([1])) is None

    def test_exposes_mired_range_corresponding_to_2700_6500k(self):
        assert MIN_MIREDS == 154  # 6500 K
        assert MAX_MIREDS == 370  # 2700 K
