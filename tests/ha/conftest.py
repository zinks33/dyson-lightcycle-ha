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
from custom_components.dyson_lightcycle.lib import LampConnectionError, SessionTiming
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
async def fake_cloud(hass: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Patch the single cloud factory in config_flow with FakeDysonCloud."""
    from custom_components.dyson_lightcycle.config_flow import clear_cached_keys

    from .cloud_fake import FakeCloudController, FakeDysonCloud

    controller = FakeCloudController()

    def _create_cloud(session: Any, country: str) -> FakeDysonCloud:
        return FakeDysonCloud(controller, session, country)

    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.config_flow.async_create_cloud",
        _create_cloud,
    )
    yield controller
    # Abort leftover flows (cancels their timers and closes cloud sessions)
    # and drop cached keys with their expiry timers.
    for flow in [
        flow for flow in hass.config_entries.flow.async_progress() if flow["handler"] == DOMAIN
    ]:
        hass.config_entries.flow.async_abort(flow["flow_id"])
    await hass.async_block_till_done()
    clear_cached_keys(hass)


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


class GuardedLamp(MockLamp):
    """MockLamp that allows only one link per lamp address across all sessions."""

    def __init__(self, *, links: dict[str, Any], link_key: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._links = links
        self._link_key = link_key

    async def connect(self) -> None:
        owner = self._links["owners"].get(self._link_key)
        if owner is not None and owner is not self:
            self._links["violations"].append(self._link_key)
            raise LampConnectionError("mock: the lamp already has a connection")
        await super().connect()
        self._links["owners"][self._link_key] = self

    async def disconnect(self) -> None:
        if self._links["owners"].get(self._link_key) is self:
            self._links["owners"][self._link_key] = None
        await super().disconnect()

    def simulate_disconnect(self) -> None:
        if self._links["owners"].get(self._link_key) is self:
            self._links["owners"][self._link_key] = None
        super().simulate_disconnect()


class HangingLamp(GuardedLamp):
    """Lamp whose connect never finishes until cancelled."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.connect_started = asyncio.Event()
        self.connect_cancelled = False
        self.disconnects = 0

    async def connect(self) -> None:
        self.connect_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.connect_cancelled = True
            raise

    async def disconnect(self) -> None:
        self.disconnects += 1
        self._reset_link()


class FlowLamps:
    """Transport factory that builds a fresh MockLamp for every session."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        # Extra MockLamp options per lamp address (for multi-lamp tests).
        self.per_address: dict[str, dict[str, Any]] = {}
        self.lamp_class: type[GuardedLamp] = GuardedLamp
        self.lamps: list[MockLamp] = []
        self.links: dict[str, Any] = {"owners": {}, "violations": []}

    def __call__(self, hass: Any, address: str, name: str) -> MockLamp:
        options = {**self.kwargs, **self.per_address.get(address.upper(), {})}
        lamp = self.lamp_class(
            name=LAMP_NAME,
            latency_ms=0.0,
            links=self.links,
            link_key=address.upper(),
            **options,
        )
        self.lamps.append(lamp)
        return lamp

    def owner(self, address: str = ADDRESS) -> MockLamp | None:
        """Return the lamp currently linked for ``address``, if any."""
        return self.links["owners"].get(address.upper())


@pytest.fixture
def flow_lamps(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Patch the transport factory used by the config flow and setup."""
    factory = FlowLamps()
    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.bleak_transport.async_create_transport",
        factory,
    )
    yield factory
    assert factory.links["violations"] == [], "two sessions were linked to the lamp at once"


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


async def choose_manual_key(hass: Any, flow_id: str) -> dict[str, Any]:
    """Pick the manual key entry option from a flow's menu."""
    return await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_key"})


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
