"""Shared fixtures for the Dyson Lightcycle Home Assistant tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from homeassistant.const import CONF_ADDRESS
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dyson_lightcycle import const
from custom_components.dyson_lightcycle.const import (
    CONF_ACCOUNT_ID,
    CONF_LTK,
    CONF_NAME,
    DOMAIN,
)
from custom_components.dyson_lightcycle.lib import SessionTiming
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK, MockLamp

ADDRESS = "AA:BB:CC:DD:EE:FF"
LAMP_NAME = "Dyson Lightcycle"
LIGHT_ENTITY = "light.dyson_lightcycle"
AUTO_ENTITY = "switch.dyson_lightcycle_auto_brightness"
MOVEMENT_ENTITY = "switch.dyson_lightcycle_movement"

# Fast timings so tests do not spend minutes on retries and handshake
# timeouts. Behaviour of the library is otherwise identical.
FAST_TIMING = SessionTiming(
    min_write_gap=0.0,
    handshake_timeout=0.15,
    attribute_timeout=0.05,
    product_info_timeout=0.15,
    ramp_settle=0.0,
    verify_delay=0.0,
    auth_failure_limit=3,
    auth_fragment_gap=0.0,
    connect_attempts=1,
    connect_retry_delay=0.01,
    reconnect_backoff=(0.02,),
    poll_interval=0.0,
    connect_timeout=0.5,
    operation_timeout=0.5,
)


@pytest.fixture(autouse=True)
def fast_session_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use fast lamp library timings in every HA layer test."""
    monkeypatch.setattr(const, "SESSION_TIMING", FAST_TIMING)
    # Keep failure timeouts short; the production value is asserted separately.
    monkeypatch.setattr(const, "CONNECT_TIMEOUT", 5.0)


class LampSwitch:
    """Holds the lamp the patched transport factory hands out."""

    def __init__(self) -> None:
        self.lamp = MockLamp(name=LAMP_NAME, latency_ms=0.0)
        self.created: list[MockLamp] = []

    def replace(self, **kwargs: Any) -> MockLamp:
        """Install a fresh mock lamp for subsequent transports."""
        self.lamp = MockLamp(name=LAMP_NAME, latency_ms=0.0, **kwargs)
        self.created.append(self.lamp)
        return self.lamp


@pytest.fixture
def lamp_switch(monkeypatch: pytest.MonkeyPatch) -> LampSwitch:
    """Patch the BLE transport factory so every session talks to a MockLamp."""
    switch = LampSwitch()
    switch.created.append(switch.lamp)

    def _create_transport(hass: Any, address: str, name: str) -> MockLamp:
        return switch.lamp

    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.bleak_transport.async_create_transport",
        _create_transport,
    )
    return switch


@pytest.fixture
def lamp(lamp_switch: LampSwitch) -> MockLamp:
    """The first mock lamp."""
    return lamp_switch.lamp


def make_entry(
    *, unique_id: str | None = None, title: str | None = None, **overrides: Any
) -> MockConfigEntry:
    """Create a MockConfigEntry with valid lamp data."""
    data: dict[str, Any] = {
        CONF_ADDRESS: ADDRESS,
        CONF_NAME: LAMP_NAME,
        CONF_LTK: DEMO_LTK,
        CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID,
    }
    data.update(overrides)
    return MockConfigEntry(
        domain=DOMAIN,
        title=title or data[CONF_NAME],
        data=data,
        unique_id=unique_id or str(data[CONF_ADDRESS]).upper(),
    )


async def setup_entry(hass: Any, entry: MockConfigEntry | None = None) -> MockConfigEntry:
    """Add and set up a config entry."""
    entry = entry or make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 5.0,  # noqa: ASYNC109 - a per-call deadline is convenient here
    message: Callable[[], str] | str = "condition",
) -> None:
    """Wait until ``predicate`` is truthy, sleeping on the event loop."""
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    assert predicate(), message() if callable(message) else message


async def wait_for_state(
    hass: Any,
    entity_id: str,
    state: str,
    *,
    timeout: float = 5.0,  # noqa: ASYNC109 - a per-call deadline is convenient here
) -> Any:
    """Wait until an entity reaches ``state`` and return its state object."""
    async with asyncio.timeout(timeout):
        while True:
            current = hass.states.get(entity_id)
            if current is not None and current.state == state:
                return current
            await asyncio.sleep(0.005)
