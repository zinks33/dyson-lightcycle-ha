"""Tests for the switches in Home Assistant's light dialog."""

from __future__ import annotations

from typing import Any

from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.const import STATE_OFF, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import (
    AUTO_ENTITY,
    LIGHT_ENTITY,
    MOVEMENT_ENTITY,
    LampSwitch,
    make_entry,
    setup_entry,
    wait_for_state,
)


def _scripts(hass: HomeAssistant) -> list[str]:
    urls = hass.data[DATA_EXTRA_MODULE_URL].urls
    return [url for url in urls if url.startswith("/dyson_lightcycle/")]


async def test_light_uses_the_dialog_the_script_defines(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
    hass_client_no_auth: Any,
) -> None:
    """The served script defines the element the light entity asks for."""
    await setup_entry(hass)
    state = await wait_for_state(hass, LIGHT_ENTITY, STATE_OFF)
    element = state.attributes["custom_ui_more_info"]

    [url] = _scripts(hass)
    client = await hass_client_no_auth()
    response = await client.get(url)
    assert response.status == 200
    source = await response.text()
    assert f'customElements.define("{element}"' in source

    # The script finds the switches by these registry values.
    registry = er.async_get(hass)
    for entity_id, key in ((AUTO_ENTITY, "auto_brightness"), (MOVEMENT_ENTITY, "movement")):
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert entry.translation_key == key
        assert f'"{key}"' in source
        assert entry.entity_category is EntityCategory.CONFIG


async def test_script_is_removed_with_the_last_lamp(
    hass: HomeAssistant, enable_custom_integrations: None, lamp_switch: LampSwitch
) -> None:
    """Unloading one of two lamps keeps the script; unloading both removes it."""
    first = await setup_entry(hass)
    second = await setup_entry(
        hass, make_entry(address="AA:BB:CC:DD:EE:01", name="Second", unique_id="AA:BB:CC:DD:EE:01")
    )
    assert len(_scripts(hass)) == 1

    assert await hass.config_entries.async_unload(first.entry_id)
    assert len(_scripts(hass)) == 1
    assert await hass.config_entries.async_unload(second.entry_id)
    assert _scripts(hass) == []
