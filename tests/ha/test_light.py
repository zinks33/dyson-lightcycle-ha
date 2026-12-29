"""Light entity tests for the Dyson Lightcycle integration."""

from __future__ import annotations

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.dyson_lightcycle import light as light_platform
from custom_components.dyson_lightcycle.const import DOMAIN
from custom_components.dyson_lightcycle.lib import LampConnectionError
from custom_components.dyson_lightcycle.lib.protocol import (
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_POWER,
    encode_kelvin,
    encode_lumens,
    percent_to_lumens,
)
from tests.mock_lamp import MockLamp

from .conftest import (
    AUTO_ENTITY,
    LIGHT_ENTITY,
    MOVEMENT_ENTITY,
    LampSwitch,
    setup_entry,
    wait_for_state,
    wait_until,
)

STATE_CHARS = (CHAR_POWER, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP)


class FailingWriteLamp(MockLamp):
    """Mock lamp that rejects state writes after a successful connect."""

    async def write(self, uuid: str, data: bytes, response: bool) -> None:
        if uuid in STATE_CHARS:
            raise LampConnectionError("mock: write rejected")
        await super().write(uuid, data, response)


async def _connected(hass: HomeAssistant, lamp: MockLamp) -> None:
    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)
    await wait_until(lambda: lamp.is_connected)


def _state_writes(lamp: MockLamp) -> list[tuple[str, bytes]]:
    return [(record.uuid, record.data) for record in lamp.writes if record.uuid in STATE_CHARS]


async def test_initial_state_and_pushes(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Lamp-side changes are pushed to the HA entities."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    assert hass.states.get(LIGHT_ENTITY).state == STATE_OFF

    lamp.press_power(True)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)

    lamp.press_brightness(50)
    await wait_until(lambda: hass.states.get(LIGHT_ENTITY).attributes["brightness"] == 128)

    lamp.press_kelvin(4200)
    await wait_until(lambda: hass.states.get(LIGHT_ENTITY).attributes["color_temp_kelvin"] == 4200)

    # A switch push travels too.
    lamp.press_movement(True)
    await wait_for_state(hass, MOVEMENT_ENTITY, STATE_ON)

    lamp.press_power(False)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)


async def test_turn_on_without_arguments_is_power_on(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """turn_on with no attributes only turns the lamp on."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    lamp.writes.clear()

    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)
    assert lamp.state.on
    writes = _state_writes(lamp)
    assert writes == [(CHAR_POWER, b"\x01")]

    # A plain "turn on" always sends power, even when the lamp is already on.
    lamp.writes.clear()
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_until(lambda: _state_writes(lamp) == [(CHAR_POWER, b"\x01")])
    await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)


async def test_turn_on_order_power_brightness_kelvin(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Power goes first when off, then brightness, then colour temperature."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    lamp.writes.clear()

    await hass.services.async_call(
        "light",
        "turn_on",
        {
            "entity_id": LIGHT_ENTITY,
            "brightness": 128,
            "color_temp_kelvin": 4000,
        },
        blocking=True,
    )

    writes = _state_writes(lamp)
    assert [uuid for uuid, _ in writes] == [
        CHAR_POWER,
        CHAR_BRIGHTNESS_LM,
        CHAR_COLOR_TEMP,
    ]
    assert writes[0][1] == b"\x01"
    assert writes[1][1] == encode_lumens(550)
    assert writes[2][1] == encode_kelvin(4000)
    assert lamp.state.on
    assert lamp.state.lumens == 550
    assert lamp.state.kelvin == 4000

    light = await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)
    assert light.attributes["brightness"] == 128
    assert light.attributes["color_temp_kelvin"] == 4000
    assert light.attributes["color_mode"] == "color_temp"

    # Lamp already on: power is not written again.
    lamp.writes.clear()
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": LIGHT_ENTITY, "color_temp_kelvin": 5000},
        blocking=True,
    )
    writes = _state_writes(lamp)
    assert [uuid for uuid, _ in writes] == [CHAR_COLOR_TEMP]
    assert writes[0][1] == encode_kelvin(5000)
    assert lamp.state.kelvin == 5000

    # Turn off only writes power.
    lamp.writes.clear()
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)
    assert _state_writes(lamp) == [(CHAR_POWER, b"\x00")]
    assert not lamp.state.on


async def test_brightness_round_trip_for_all_levels(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Every HA brightness 1..255 reports back stably and never 0."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)

    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)

    for level in range(1, 256):
        percent = light_platform.brightness_to_percent(level)
        expected = light_platform.percent_to_brightness(percent)
        # The mapping is a fixed point: setting the reported value keeps it.
        assert light_platform.brightness_to_percent(expected) == percent
        assert 1 <= expected <= 255
        assert abs(expected - level) <= 2

        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": LIGHT_ENTITY, "brightness": level},
            blocking=True,
        )
        state = hass.states.get(LIGHT_ENTITY)
        reported = state.attributes.get("brightness")
        assert reported == expected, f"level {level} reported {reported}"
        assert reported != 0
        # The lamp physically holds the matching lumen value.
        assert lamp.state.lumens == percent_to_lumens(percent)


async def test_brightness_zero_from_lamp_reports_one(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """The lamp's minimum (0 %) must never surface as HA brightness 0."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_for_state(hass, LIGHT_ENTITY, STATE_ON)

    lamp.press_brightness(0)
    await wait_until(lambda: lamp.state.lumens == 100)
    await wait_until(lambda: hass.states.get(LIGHT_ENTITY).attributes["brightness"] == 1)

    # And setting HA brightness 1 reaches the lamp's minimum.
    lamp.writes.clear()
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": LIGHT_ENTITY, "brightness": 1},
        blocking=True,
    )
    assert _state_writes(lamp) == [(CHAR_BRIGHTNESS_LM, encode_lumens(100))]
    assert hass.states.get(LIGHT_ENTITY).attributes["brightness"] == 1


async def test_unavailable_on_disconnect_and_recovers(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """A link loss makes entities unavailable; the session reconnects."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass)
    await _connected(hass, lamp)

    lamp.simulate_disconnect()
    await wait_for_state(hass, LIGHT_ENTITY, STATE_UNAVAILABLE)
    assert hass.states.get(AUTO_ENTITY).state == (STATE_UNAVAILABLE)
    assert hass.states.get(MOVEMENT_ENTITY).state == (STATE_UNAVAILABLE)

    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF, timeout=10.0)
    await wait_until(lambda: entry.runtime_data.session.connected)


async def test_command_failure_is_translated_error(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """A failed command surfaces as a translated HomeAssistantError."""
    lamp = FailingWriteLamp(name="Dyson Lightcycle", latency_ms=0.0)
    lamp_switch.lamp = lamp
    entry = await setup_entry(hass)
    await _connected(hass, lamp)

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True
        )
    err = excinfo.value
    assert err.translation_domain == DOMAIN
    assert err.translation_key == "command_failed"
    assert err.translation_placeholders is not None
    assert "error" in err.translation_placeholders
    assert "write rejected" in str(err)
    # The optimistic state was rolled back by the session.
    assert not entry.runtime_data.session.state.on
    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": LIGHT_ENTITY, "brightness": 128},
            blocking=True,
        )
    assert excinfo.value.translation_key == "command_failed"
