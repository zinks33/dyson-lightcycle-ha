"""Setup, unload, availability and reauth tests for Dyson Lightcycle."""

from __future__ import annotations

import asyncio
import logging

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dyson_lightcycle.const import (
    CONF_LTK,
    CONF_NAME,
    DOMAIN,
    MANUFACTURER,
    MODEL,
)
from custom_components.dyson_lightcycle.lib import LampAuthError
from tests.mock_lamp import MockLamp

from .conftest import (
    ADDRESS,
    AUTO_ENTITY,
    LAMP_NAME,
    LIGHT_ENTITY,
    MOVEMENT_ENTITY,
    LampSwitch,
    make_entry,
    setup_entry,
    wait_for_state,
    wait_until,
)

WRONG_LTK = "ffeeddccbbaa99887766554433221100"


class FlakyAuthLamp(MockLamp):
    """Lamp that stays silent on the handshake while ``reject_handshakes`` > 0."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.reject_handshakes = 1000

    def _on_reauth_a(self, payload: bytes) -> None:
        if self.reject_handshakes > 0:
            self.reject_handshakes -= 1
            return
        super()._on_reauth_a(payload)


async def test_setup_connects_and_creates_device(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Setup starts the session and entities appear once the lamp answers."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not None
    light = await wait_for_state(hass, LIGHT_ENTITY, "off")
    assert light.attributes["supported_color_modes"] == ["color_temp"]
    assert light.attributes["min_color_temp_kelvin"] == 2700
    assert light.attributes["max_color_temp_kelvin"] == 6500
    assert hass.states.get(AUTO_ENTITY).state == "off"
    assert hass.states.get(MOVEMENT_ENTITY).state == "off"

    # Turning it on reports color mode, brightness and colour temperature.
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT_ENTITY}, blocking=True)
    light = await wait_for_state(hass, LIGHT_ENTITY, "on")
    assert light.attributes["color_mode"] == "color_temp"
    assert light.attributes["brightness"] == 255
    assert light.attributes["color_temp_kelvin"] == 2700
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT_ENTITY}, blocking=True)
    await wait_for_state(hass, LIGHT_ENTITY, "off")

    # Product info arrived and was written to the device registry.
    session = entry.runtime_data.session

    def _device() -> dr.DeviceEntry | None:
        registry = dr.async_get(hass)
        return registry.async_get_device_by_identifier((DOMAIN, ADDRESS), entry.entry_id)

    async def _has_firmware() -> None:
        while True:
            device = _device()
            if (
                device is not None
                and device.sw_version is not None
                and session.product_info is not None
            ):
                return
            await asyncio.sleep(0.005)

    async with asyncio.timeout(5):
        await _has_firmware()
    device = _device()
    assert device is not None
    assert device.manufacturer == MANUFACTURER
    assert device.model == MODEL
    assert device.serial_number == LAMP_NAME
    assert device.name == LAMP_NAME
    assert device.sw_version == session.product_info.firmware
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, ADDRESS)}
    assert device.identifiers == {(DOMAIN, ADDRESS)}
    assert lamp.is_connected


async def test_setup_with_unreachable_lamp_then_recovery(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """An out-of-range lamp does not fail setup; entities recover by themselves."""
    # The first 25 connect attempts fail (lamp out of range), then it answers.
    lamp = lamp_switch.replace(
        fail_connects=25, initial={"on": True, "lumens": 550, "kelvin": 4000}
    )
    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    light = hass.states.get(LIGHT_ENTITY)
    assert light is not None
    assert light.state == STATE_UNAVAILABLE
    assert hass.states.get(AUTO_ENTITY).state == (STATE_UNAVAILABLE)
    await wait_until(lambda: lamp.connect_count >= 2)

    # The lamp comes into range: the session reconnects without any HA action.
    light = await wait_for_state(hass, LIGHT_ENTITY, "on", timeout=10.0)
    assert lamp.is_connected
    assert light.attributes["brightness"] == 128
    assert light.attributes["color_temp_kelvin"] == 4000
    attempts = lamp.connect_count
    await asyncio.sleep(0.1)
    assert lamp.connect_count == attempts


async def test_unload_stops_session_and_releases_lamp(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Unloading stops the session and disconnects from the lamp."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    session = entry.runtime_data.session
    assert lamp.is_connected
    attempts = lamp.connect_count

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not session.connected
    assert not lamp.is_connected
    await asyncio.sleep(0.1)
    assert lamp.connect_count == attempts
    hass_state = hass.states.get(LIGHT_ENTITY)
    assert hass_state is None or hass_state.state == STATE_UNAVAILABLE


async def test_homeassistant_stop_releases_lamp(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """HA shutdown stops the session and releases the lamp."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    session = entry.runtime_data.session
    assert lamp.is_connected

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await wait_until(lambda: not lamp.is_connected and not session.connected)
    attempts = lamp.connect_count
    await asyncio.sleep(0.1)
    assert lamp.connect_count == attempts
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_when_never_connected(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """Unloading an entry whose lamp was never reachable is clean."""
    lamp = lamp_switch.replace(fail_connects=10**6)
    entry = await setup_entry(hass)
    session = entry.runtime_data.session
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not session.connected
    assert not lamp.is_connected
    attempts = lamp.connect_count
    await asyncio.sleep(0.1)
    assert lamp.connect_count == attempts


async def test_reauth_started_once_on_rejected_key(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """A LampAuthError from the session starts reauth once, not repeatedly."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass, make_entry(**{CONF_LTK: WRONG_LTK}))
    session = entry.runtime_data.session

    await wait_until(lambda: isinstance(session.last_error, LampAuthError), timeout=10.0)
    await wait_until(
        lambda: any(
            flow["handler"] == DOMAIN and flow["context"]["source"] == "reauth"
            for flow in hass.config_entries.flow.async_progress()
        ),
        timeout=5.0,
    )
    assert lamp.connect_count >= 1
    flows = [
        flow for flow in hass.config_entries.flow.async_progress() if flow["handler"] == DOMAIN
    ]
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert flows[0]["step_id"] == "reauth_confirm"

    # More rejected handshakes must not spawn further reauth flows.
    await asyncio.sleep(0.5)
    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["handler"] == DOMAIN and flow["context"]["source"] == "reauth"
    ]
    assert len(reauth_flows) == 1


async def test_setup_invalid_stored_keys(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """A broken stored key fails setup instead of retrying forever."""
    lamp = lamp_switch.lamp
    entry = make_entry(**{CONF_LTK: "not-a-key"})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert lamp.connect_count == 0


async def test_logs_availability_transitions_once_at_info(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log once at info when the lamp becomes unavailable and once on recovery."""
    lamp = lamp_switch.lamp
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")

    with caplog.at_level(logging.INFO, logger="custom_components.dyson_lightcycle"):
        caplog.clear()
        lamp.simulate_disconnect()
        await wait_for_state(hass, LIGHT_ENTITY, STATE_UNAVAILABLE)
        # The session reconnects on its own; wait for the lamp to be back.
        await wait_until(lambda: entry.runtime_data.session.connected and lamp.is_connected)
        await wait_for_state(hass, LIGHT_ENTITY, "off")
        await asyncio.sleep(0.3)

    records = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.dyson_lightcycle"
    ]
    assert [level for level, _ in records] == [logging.INFO, logging.INFO]
    assert "unavailable" in records[0][1]
    assert "connected" in records[1][1]


async def test_setup_failure_starts_nothing(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When platform setup fails, the session was never started."""
    lamp = lamp_switch.lamp

    async def _failing_forward(entry_: object, platforms: object) -> None:
        raise ConfigEntryError("forward failed")

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", _failing_forward)
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    await asyncio.sleep(0.1)
    assert lamp.connect_count == 0
    assert not lamp.is_connected
    assert hass.states.get(LIGHT_ENTITY) is None


async def test_successful_connection_clears_reauth_and_aborts_open_flow(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    lamp_switch: LampSwitch,
) -> None:
    """A false reauth alarm clears itself once the lamp connects."""
    lamp = FlakyAuthLamp(name=LAMP_NAME, latency_ms=0.0)
    lamp_switch.lamp = lamp
    entry = await setup_entry(hass)
    session = entry.runtime_data.session

    def _reauth_flows() -> list[dict[str, object]]:
        return [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN and flow["context"]["source"] == "reauth"
        ]

    # Rejected handshakes lead to LampAuthError and an open reauth flow.
    await wait_until(lambda: isinstance(session.last_error, LampAuthError), timeout=10.0)
    await wait_until(lambda: len(_reauth_flows()) == 1, timeout=5.0)
    assert not session.connected

    # The lamp answers again: the session connects, the false alarm is dropped.
    lamp.reject_handshakes = 0
    await wait_until(lambda: session.connected and session.last_error is None, timeout=10.0)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    await wait_until(lambda: not _reauth_flows(), timeout=5.0)

    # The request flag was reset on the successful connection, so a later
    # rejection asks for reauth again.
    lamp.reject_handshakes = 1000
    lamp.simulate_disconnect()
    await wait_until(lambda: len(_reauth_flows()) == 1, timeout=10.0)
    assert isinstance(session.last_error, LampAuthError)


def test_entry_data_uses_uppercase_unique_id() -> None:
    """Guard against accidentally changing the unique id scheme."""
    entry: MockConfigEntry = make_entry()
    assert entry.unique_id == ADDRESS
    assert entry.data[CONF_NAME] == LAMP_NAME
