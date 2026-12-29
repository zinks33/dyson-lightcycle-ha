"""Base entity for the Dyson Lightcycle integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import (
    CONNECTION_BLUETOOTH,
    DeviceInfo,
)
from homeassistant.helpers.device_registry import async_get as async_get_device_registry
from homeassistant.helpers.entity import Entity

from .const import CONF_NAME, DOMAIN, MANUFACTURER, MODEL
from .lib import LampError

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry


def command_failed(err: LampError) -> HomeAssistantError:
    """Wrap a lamp library error in a translated HomeAssistantError."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_failed",
        translation_placeholders={"error": str(err) or type(err).__name__},
    )


class DysonLightcycleEntity(Entity):
    """Common behaviour: one persistent session, state pushed by the library."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: DysonLightcycleConfigEntry, key: str) -> None:
        self._session = entry.runtime_data.session
        self._entry_id = entry.entry_id
        address: str = entry.data[CONF_ADDRESS]
        name: str = entry.data.get(CONF_NAME) or address
        self._address = address
        self._attr_unique_id = f"{address}_{key}"
        product_info = self._session.product_info
        self._firmware: str | None = product_info.firmware if product_info is not None else None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            connections={(CONNECTION_BLUETOOTH, address)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=name,
            serial_number=name,
            sw_version=self._firmware,
        )

    @property
    def available(self) -> bool:
        """Entities are unavailable until the lamp is connected."""
        return self._session.connected

    async def async_added_to_hass(self) -> None:
        """Listen for state, connection and product info changes."""
        self.async_on_remove(self._session.add_listener(self._handle_session_update))
        self._async_sync_device_registry()

    @callback
    def _handle_session_update(self) -> None:
        self._async_sync_device_registry()
        self.async_write_ha_state()

    @callback
    def _async_sync_device_registry(self) -> None:
        """Record the lamp firmware once product info has arrived."""
        product_info = self._session.product_info
        if product_info is None or not product_info.firmware:
            return
        firmware = product_info.firmware
        if self.hass is None:
            self._firmware = firmware
            return
        registry = async_get_device_registry(self.hass)
        device = registry.async_get_device_by_identifier((DOMAIN, self._address), self._entry_id)
        if device is None:
            return
        if device.sw_version != firmware:
            registry.async_update_device(device.id, sw_version=firmware)
        self._firmware = firmware
