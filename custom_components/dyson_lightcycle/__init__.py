"""The Dyson Lightcycle integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from . import bleak_transport, const
from .const import (
    CONF_ACCOUNT_ID,
    CONF_LTK,
    CONF_NAME,
    DOMAIN,
    PLATFORMS,
)
from .lib import (
    LampAuthError,
    LampSession,
    LampTransport,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

STATIC_URL = f"/{DOMAIN}"
STATIC_DIR = Path(__file__).parent / "www"


@dataclass
class DysonLightcycleRuntime:
    """Objects kept for a loaded config entry."""

    session: LampSession
    transport: LampTransport
    monitor: _SessionMonitor


type DysonLightcycleConfigEntry = ConfigEntry[DysonLightcycleRuntime]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the script that adds the lamp's switches to the light dialog."""
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(STATIC_DIR), True)]
    )
    return True


async def _async_script_url(hass: HomeAssistant) -> str:
    # The version makes browsers load the new file after an update.
    integration = await async_get_integration(hass, DOMAIN)
    return f"{STATIC_URL}/more-info.js?v={integration.version}"


async def async_setup_entry(hass: HomeAssistant, entry: DysonLightcycleConfigEntry) -> None:
    """Set up Dyson Lightcycle from a config entry.

    The lamp is allowed to be out of range during startup: the session keeps
    reconnecting in the background and entities are unavailable until it is
    connected.
    """
    data = entry.data
    address: str = data[CONF_ADDRESS]
    name: str = data.get(CONF_NAME) or address

    try:
        transport = bleak_transport.async_create_transport(hass, address, name)
        session = LampSession(
            name=name,
            transport=transport,
            ltk=data[CONF_LTK],
            account_id=data[CONF_ACCOUNT_ID],
            timing=const.SESSION_TIMING,
        )
    except ValueError as err:
        # Stored keys are validated in the config flow; reaching this means
        # the entry data itself is broken and retrying cannot fix it.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_keys",
            translation_placeholders={"error": str(err)},
        ) from err

    monitor = _SessionMonitor(hass, entry, session, name)
    entry.runtime_data = DysonLightcycleRuntime(
        session=session, transport=transport, monitor=monitor
    )
    entry.async_on_unload(session.add_listener(monitor.handle_update))

    add_extra_js_url(hass, await _async_script_url(hass))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Start connecting only after setup succeeded: a failed setup leaves
    # nothing running.
    session.start()

    async def _async_stop(event: Event) -> None:
        """Release the lamp when Home Assistant stops."""
        monitor.stop()
        await session.stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))


class _SessionMonitor:
    """Logs availability transitions and starts reauth on a rejected key.

    The lamp library counts rejected handshakes itself and raises
    LampAuthError only after several consecutive rejections, so a single
    LampAuthError in ``last_error`` is trusted.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: DysonLightcycleConfigEntry,
        session: LampSession,
        name: str,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._session = session
        self._name = name
        self._was_connected = False
        self._reauth_requested = False
        self._paused = False
        self._stopped = False

    @callback
    def pause(self) -> None:
        """Pause reactions while the config flow uses the lamp."""
        self._paused = True

    @callback
    def resume(self) -> None:
        """Resume reactions after a paused config flow validation."""
        self._paused = False

    @callback
    def stop(self) -> None:
        """Stop reacting: the entry is unloading or HA is stopping."""
        self._stopped = True

    @callback
    def handle_update(self) -> None:
        """React to a state, connection or error change."""
        if self._stopped:
            return
        session = self._session
        connected = session.connected
        if self._paused:
            # The config flow stopped the session on purpose: not a fault and
            # no reason to ask for reauthentication.
            self._was_connected = connected
            return
        if connected and not self._was_connected:
            _LOGGER.info("Lamp %s is connected", self._name)
            self._reauth_requested = False
            self._async_abort_reauth_flows()
        elif not connected and self._was_connected:
            error = session.last_error
            if error is None:
                _LOGGER.info("Lamp %s is unavailable", self._name)
            else:
                _LOGGER.info("Lamp %s is unavailable: %s", self._name, error)
        self._was_connected = connected

        if isinstance(session.last_error, LampAuthError) and not self._reauth_requested:
            self._reauth_requested = True
            _LOGGER.warning(
                "Lamp %s rejected the lamp key; starting reauthentication",
                self._name,
            )
            self._entry.async_start_reauth(self._hass)

    @callback
    def _async_abort_reauth_flows(self) -> None:
        """Drop any reauth flow left open from an earlier rejection."""
        for flow in self._entry.async_get_active_flows(self._hass, {SOURCE_REAUTH}):
            self._hass.config_entries.flow.async_abort(flow["flow_id"])


async def async_unload_entry(hass: HomeAssistant, entry: DysonLightcycleConfigEntry) -> None:
    """Unload a config entry and release the lamp."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    entry.runtime_data.monitor.stop()
    await entry.runtime_data.session.stop()
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        remove_extra_js_url(hass, await _async_script_url(hass))
