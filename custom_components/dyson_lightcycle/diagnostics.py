"""Diagnostics support for the Dyson Lightcycle integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ACCOUNT_ID, CONF_LTK, CONF_NAME

if TYPE_CHECKING:
    from . import DysonLightcycleConfigEntry

# The advertised name doubles as the serial number, and the address/unique id
# identify the physical lamp, so all of them are treated as secrets here.
TO_REDACT = {
    CONF_LTK,
    CONF_ACCOUNT_ID,
    CONF_NAME,
    "address",
    "title",
    "unique_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DysonLightcycleConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, with keys and identifiers redacted."""
    session = entry.runtime_data.session
    state = session.state
    product_info = session.product_info
    last_error = session.last_error
    return {
        "entry": async_redact_data(
            {
                "title": entry.title,
                "unique_id": entry.unique_id,
                "data": dict(entry.data),
            },
            TO_REDACT,
        ),
        "connected": session.connected,
        "state": {
            "on": state.on,
            "brightness": state.brightness,
            "kelvin": state.kelvin,
            "daylight": state.daylight,
            "auto_brightness": state.auto_brightness,
            "movement": state.movement,
            "preset": state.preset,
        },
        "product_info": (
            None
            if product_info is None
            else {
                "product_type": product_info.product_type,
                "firmware": product_info.firmware,
            }
        ),
        "last_error": None if last_error is None else type(last_error).__name__,
    }
