"""Switch entity tests for the Dyson Lightcycle integration."""

from __future__ import annotations

import pytest
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.dyson_lightcycle.const import DOMAIN
from custom_components.dyson_lightcycle.lib import LampConnectionError
from custom_components.dyson_lightcycle.lib.protocol import (
    CHAR_AUTO_BRIGHTNESS,
    CHAR_MOVEMENT,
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


class RejectingSwitchLamp(MockLamp):
    """Mock lamp that rejects the mode switch writes."""

    async def write(self, uuid: str, data: bytes, response: bool) -> None:
        if uuid in (CHAR_AUTO_BRIGHTNESS, CHAR_MOVEMENT):
            raise LampConnectionError("mock: switch write rejected")
        await super().write(uuid, data, response)


async def _connected(hass: HomeAssistant, lamp: MockLamp) -> None:
    await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)
    await wait_until(lambda: lamp.is_connected)


async def test_auto_brightness_switch(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """The Auto button is a switch in both directions."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    assert hass.states.get(AUTO_ENTITY).state == STATE_OFF

    await hass.services.async_call("switch", "turn_on", {"entity_id": AUTO_ENTITY}, blocking=True)
    await wait_for_state(hass, AUTO_ENTITY, STATE_ON)
    assert lamp.state.auto_brightness

    # The lamp's own button pushes the same state.
    lamp.press_auto_brightness(False)
    await wait_for_state(hass, AUTO_ENTITY, STATE_OFF)
    lamp.press_auto_brightness(True)
    await wait_for_state(hass, AUTO_ENTITY, STATE_ON)

    await hass.services.async_call("switch", "turn_off", {"entity_id": AUTO_ENTITY}, blocking=True)
    await wait_for_state(hass, AUTO_ENTITY, STATE_OFF)
    assert not lamp.state.auto_brightness


async def test_movement_switch(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """The movement button is a switch in both directions."""
    lamp = lamp_switch.lamp
    await setup_entry(hass)
    await _connected(hass, lamp)
    assert hass.states.get(MOVEMENT_ENTITY).state == STATE_OFF

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": MOVEMENT_ENTITY}, blocking=True
    )
    await wait_for_state(hass, MOVEMENT_ENTITY, STATE_ON)
    assert lamp.state.movement

    lamp.press_movement(False)
    await wait_for_state(hass, MOVEMENT_ENTITY, STATE_OFF)
    lamp.press_movement(True)
    await wait_for_state(hass, MOVEMENT_ENTITY, STATE_ON)

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": MOVEMENT_ENTITY}, blocking=True
    )
    await wait_for_state(hass, MOVEMENT_ENTITY, STATE_OFF)
    assert not lamp.state.movement


@pytest.mark.parametrize("entity_id", [AUTO_ENTITY, MOVEMENT_ENTITY])
async def test_switch_command_failure_is_translated_error(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
    entity_id: str,
) -> None:
    """A failed switch write surfaces as a translated HomeAssistantError."""
    lamp = RejectingSwitchLamp(name="Dyson Lightcycle", latency_ms=0.0)
    lamp_switch.lamp = lamp
    await setup_entry(hass)
    await _connected(hass, lamp)

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    err = excinfo.value
    assert err.translation_domain == DOMAIN
    assert err.translation_key == "command_failed"
    assert err.translation_placeholders is not None
    assert "write rejected" in err.translation_placeholders["error"]
    await wait_for_state(hass, entity_id, STATE_OFF)


async def test_entity_names_and_unique_ids(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """The light is the main entity; switches are named after the device."""
    await setup_entry(hass)
    await _connected(hass, lamp_switch.lamp)
    light = hass.states.get(LIGHT_ENTITY)
    assert light is not None
    assert light.entity_id == "light.dyson_lightcycle"
    assert light.attributes["friendly_name"] == "Dyson Lightcycle"
    auto = hass.states.get(AUTO_ENTITY)
    movement = hass.states.get(MOVEMENT_ENTITY)
    assert auto is not None
    assert movement is not None
    assert auto.entity_id == "switch.dyson_lightcycle_auto_brightness"
    assert movement.entity_id == "switch.dyson_lightcycle_movement"
    assert auto.attributes["friendly_name"] == "Dyson Lightcycle Auto brightness"
    assert movement.attributes["friendly_name"] == "Dyson Lightcycle Movement"

    from homeassistant.helpers.icon import async_get_icons

    icons = await async_get_icons(hass, "entity", ["dyson_lightcycle"])
    switches = icons["dyson_lightcycle"]["switch"]
    assert switches["auto_brightness"]["default"] == "mdi:brightness-auto"
    assert switches["movement"]["default"] == "mdi:motion-sensor"
