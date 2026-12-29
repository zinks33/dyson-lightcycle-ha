"""Light platform for the Dyson Lightcycle integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, override

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import DysonLightcycleEntity, command_failed
from .lib import LampError
from .lib.protocol import MAX_KELVIN, MIN_KELVIN

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry

PARALLEL_UPDATES = 1


def brightness_to_percent(brightness: float) -> int:
    """Map HA brightness (1-255) onto the lamp's 0-100 % scale."""
    clamped = min(255.0, max(1.0, float(brightness)))
    return round((clamped - 1) * 100 / 254)


def percent_to_brightness(percent: int) -> int:
    """Map the lamp's 0-100 % scale onto HA brightness (1-255), never 0."""
    clamped = min(100, max(0, int(percent)))
    return 1 + round(clamped * 254 / 100)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DysonLightcycleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lightcycle light."""
    async_add_entities([DysonLightcycleLight(entry)])


class DysonLightcycleLight(DysonLightcycleEntity, LightEntity):
    """The lamp itself: power, brightness and colour temperature."""

    _attr_name = None
    # Home Assistant's light dialog shows this element from www/more-info.js.
    _attr_extra_state_attributes: ClassVar[dict[str, Any]] = {
        "custom_ui_more_info": "dyson-lightcycle-more-info"
    }
    _unrecorded_attributes = frozenset({"custom_ui_more_info"})
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.COLOR_TEMP}
    _attr_color_mode = ColorMode.COLOR_TEMP
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN

    def __init__(self, entry: DysonLightcycleConfigEntry) -> None:
        super().__init__(entry, "light")

    @property
    @override
    def is_on(self) -> bool:
        return self._session.state.on

    @property
    @override
    def brightness(self) -> int:
        return percent_to_brightness(self._session.state.brightness)

    @property
    @override
    def color_temp_kelvin(self) -> int:
        return self._session.state.kelvin

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the lamp on, optionally setting brightness and colour temp.

        Power goes first (only when the lamp is off) so the other settings
        apply to a lit lamp, then brightness, then colour temperature.
        """
        session = self._session
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
        try:
            if not session.state.on or (brightness is None and kelvin is None):
                # A plain "turn on" always sends power, even if the mirror
                # already believes the lamp is on.
                await session.set_power(True)
            if brightness is not None:
                await session.set_brightness(brightness_to_percent(brightness))
            if kelvin is not None:
                await session.set_kelvin(int(kelvin))
        except LampError as err:
            raise command_failed(err) from err

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the lamp off."""
        try:
            await self._session.set_power(False)
        except LampError as err:
            raise command_failed(err) from err
