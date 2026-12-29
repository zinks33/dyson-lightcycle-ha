"""Switch platform for the Dyson Lightcycle integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import DysonLightcycleEntity, command_failed
from .lib import LampError

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry

PARALLEL_UPDATES = 1

SWITCHES: tuple[SwitchEntityDescription, ...] = (
    SwitchEntityDescription(key="auto_brightness", translation_key="auto_brightness"),
    SwitchEntityDescription(key="movement", translation_key="movement"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DysonLightcycleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the lamp's own Auto and movement buttons as switches."""
    async_add_entities(DysonLightcycleSwitch(entry, description) for description in SWITCHES)


class DysonLightcycleSwitch(DysonLightcycleEntity, SwitchEntity):
    """One of the lamp's latching mode buttons."""

    # A setting of the lamp, listed under Configuration on its device page.
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, entry: DysonLightcycleConfigEntry, description: SwitchEntityDescription
    ) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description
        self._attr_translation_key = description.translation_key

    @property
    @override
    def is_on(self) -> bool:
        return bool(getattr(self._session.state, self.entity_description.key))

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        key = self.entity_description.key
        setter = (
            self._session.set_auto_brightness
            if key == "auto_brightness"
            else self._session.set_movement
        )
        try:
            await setter(on)
        except LampError as err:
            raise command_failed(err) from err
