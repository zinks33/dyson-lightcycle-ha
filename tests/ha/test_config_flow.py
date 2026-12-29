"""Config flow tests for the Dyson Lightcycle integration."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest
from homeassistant.components.bluetooth import (
    SOURCE_LOCAL,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant.components.bluetooth import (
    generate_advertisement_data,
    generate_ble_device,
    inject_bluetooth_service_info_bleak,
)

from custom_components.dyson_lightcycle import const
from custom_components.dyson_lightcycle.const import (
    CONF_ACCOUNT_ID,
    CONF_LTK,
    CONF_NAME,
    DOMAIN,
    SERVICE_UUID,
)
from custom_components.dyson_lightcycle.lib import LampAuthError, LampConnectionError
from tests.mock_lamp import DEMO_ACCOUNT_ID, DEMO_LTK, MockLamp

from .conftest import (
    ADDRESS,
    LAMP_NAME,
    LIGHT_ENTITY,
    make_entry,
    setup_entry,
    wait_for_state,
    wait_until,
)

# Captured before the test fixtures shorten it.
_PRODUCTION_CONNECT_TIMEOUT = const.CONNECT_TIMEOUT

OTHER_ADDRESS = "11:22:33:44:55:66"
NEW_LTK = "ffeeddccbbaa99887766554433221100"
NEW_ACCOUNT = "11111111-2222-4333-8444-555555555555"
NON_LAMP_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb"


def make_service_info(
    address: str = ADDRESS,
    name: str = LAMP_NAME,
    service_uuids: tuple[str, ...] = (SERVICE_UUID,),
) -> BluetoothServiceInfoBleak:
    """Build a Bluetooth service info as the bluetooth manager would."""
    device = generate_ble_device(address=address, name=name)
    adv = generate_advertisement_data(
        local_name=name,
        service_uuids=list(service_uuids),
        rssi=-60,
        tx_power=-10,
    )
    return BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=-60,
        manufacturer_data=adv.manufacturer_data,
        service_data=adv.service_data,
        service_uuids=adv.service_uuids,
        source=SOURCE_LOCAL,
        device=device,
        advertisement=adv,
        connectable=True,
        time=time.monotonic(),
        tx_power=-10,
        raw=b"",
    )


class GuardedLamp(MockLamp):
    """MockLamp that allows only one link to the lamp across all sessions."""

    def __init__(self, *, links: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._links = links

    async def connect(self) -> None:
        owner = self._links["owner"]
        if owner is not None and owner is not self:
            self._links["violations"].append("second link attempted")
            raise LampConnectionError("mock: the lamp already has a connection")
        await super().connect()
        self._links["owner"] = self

    async def disconnect(self) -> None:
        if self._links["owner"] is self:
            self._links["owner"] = None
        await super().disconnect()

    def simulate_disconnect(self) -> None:
        if self._links["owner"] is self:
            self._links["owner"] = None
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
        self.lamp_class: type[GuardedLamp] = GuardedLamp
        self.lamps: list[MockLamp] = []
        self.links: dict[str, Any] = {"owner": None, "violations": []}

    def __call__(self, hass: Any, address: str, name: str) -> MockLamp:
        lamp = self.lamp_class(name=LAMP_NAME, latency_ms=0.0, links=self.links, **self.kwargs)
        self.lamps.append(lamp)
        return lamp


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


async def _init_bluetooth_flow(
    hass: HomeAssistant, info: BluetoothServiceInfoBleak | None = None
) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=info or make_service_info(),
    )


async def _submit_and_wait(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Submit a form step that shows a progress dialog, then get the result."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        assert result["step_id"] == "connecting"
        assert result["progress_action"] == "connecting"
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)
    return result


async def test_bluetooth_discovery_creates_entry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Bluetooth discovery asks for the keys and creates the entry."""
    result = await _init_bluetooth_flow(hass, make_service_info(address=ADDRESS.lower()))
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "name": LAMP_NAME,
        "address": ADDRESS,
    }
    flow_id = result["flow_id"]

    # The form uses password text selectors for both secrets.
    schema = result["data_schema"]
    assert schema is not None

    result = await _submit_and_wait(
        hass,
        flow_id,
        {
            CONF_LTK: "00112233-4455-6677-8899-AABBCCDDEEFF",
            CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID.upper(),
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == LAMP_NAME
    assert result["data"] == {
        CONF_ADDRESS: ADDRESS,
        CONF_NAME: LAMP_NAME,
        CONF_LTK: DEMO_LTK,
        CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID,
    }
    entry = result["result"]
    assert entry.unique_id == ADDRESS
    assert entry.domain == DOMAIN

    # The temporary session was stopped: its lamp is disconnected and no
    # background reconnect keeps hammering it.
    validation_lamp = flow_lamps.lamps[0]
    assert validation_lamp.connect_count == 1
    assert not validation_lamp.is_connected
    await asyncio.sleep(0.1)
    assert validation_lamp.connect_count == 1
    assert not validation_lamp.is_connected

    # The new entry is set up right away with a fresh session.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(flow_lamps.lamps) == 2
    assert flow_lamps.lamps[1].is_connected


async def test_bluetooth_discovery_duplicate_aborts(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """A lamp that is already configured is not added again."""
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await _init_bluetooth_flow(hass, make_service_info(address=ADDRESS.lower()))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert flow_lamps.lamps == []


async def test_bluetooth_discovery_in_progress_aborts(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """A second discovery of the same lamp while a flow is open aborts."""
    first = await _init_bluetooth_flow(hass)
    assert first["type"] is FlowResultType.FORM
    second = await _init_bluetooth_flow(hass)
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"

    # Cancelling the first flow lets a new one start.
    hass.config_entries.flow.async_abort(first["flow_id"])
    await hass.async_block_till_done()
    third = await _init_bluetooth_flow(hass)
    assert third["type"] is FlowResultType.FORM


async def test_bluetooth_discovery_ignores_other_devices(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """A device without the lamp service is not handled."""
    result = await _init_bluetooth_flow(hass, make_service_info(service_uuids=(NON_LAMP_SERVICE,)))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
    assert flow_lamps.lamps == []


async def test_confirm_rejects_malformed_keys(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Format errors are reported per field without touching Bluetooth."""
    result = await _init_bluetooth_flow(hass)
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: "xyz", CONF_ACCOUNT_ID: "not-a-uuid"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {
        CONF_LTK: "invalid_ltk",
        CONF_ACCOUNT_ID: "invalid_account",
    }
    # A short key and a non-hex key are both rejected.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: "00112233445566778899aabbccddee", CONF_ACCOUNT_ID: "zz"}
    )
    assert result["errors"] == {
        CONF_LTK: "invalid_ltk",
        CONF_ACCOUNT_ID: "invalid_account",
    }
    assert flow_lamps.lamps == []


async def test_confirm_wrong_key_then_success(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """A rejected key shows invalid_auth; the session is stopped; retry works."""
    result = await _init_bluetooth_flow(hass)
    flow_id = result["flow_id"]

    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: NEW_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "invalid_auth"}

    # Temporary session stopped on the failure path too.
    failed_lamp = flow_lamps.lamps[0]
    attempts = failed_lamp.connect_count
    assert not failed_lamp.is_connected
    await asyncio.sleep(0.1)
    assert failed_lamp.connect_count == attempts
    assert not failed_lamp.is_connected

    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LTK] == DEMO_LTK
    validation_lamp = flow_lamps.lamps[1]
    assert not validation_lamp.is_connected
    assert validation_lamp.connect_count == 1


async def test_confirm_wrong_account_shows_invalid_auth(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """A wrong (but well-formed) account ID is rejected by the lamp."""
    result = await _init_bluetooth_flow(hass)
    flow_id = result["flow_id"]
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: NEW_ACCOUNT}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "invalid_auth"}
    assert not flow_lamps.lamps[0].is_connected


async def test_confirm_cannot_connect(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable lamp gives cannot_connect and the session is stopped."""
    flow_lamps.kwargs = {"fail_connects": 10**6}
    monkeypatch.setattr(const, "CONNECT_TIMEOUT", 0.4)

    result = await _init_bluetooth_flow(hass)
    flow_id = result["flow_id"]
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "cannot_connect"}

    lamp = flow_lamps.lamps[0]
    attempts = lamp.connect_count
    assert attempts >= 1
    assert not lamp.is_connected
    await asyncio.sleep(0.1)
    assert lamp.connect_count == attempts


async def test_closing_dialog_stops_temporary_session(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Closing the progress dialog while connecting releases the lamp."""
    flow_lamps.lamp_class = HangingLamp
    result = await _init_bluetooth_flow(hass)
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    lamp = flow_lamps.lamps[0]
    assert isinstance(lamp, HangingLamp)
    await asyncio.wait_for(lamp.connect_started.wait(), 5)

    # The user closes the dialog.
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    await wait_until(lambda: lamp.disconnects >= 1)
    assert lamp.connect_cancelled
    assert not lamp.is_connected
    assert not [
        flow for flow in hass.config_entries.flow.async_progress() if flow["flow_id"] == flow_id
    ]


async def test_user_flow_no_devices(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user step aborts when nothing suitable is discovered."""
    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.config_flow.async_discovered_service_info",
        lambda hass: [],
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_flow_lists_only_unconfigured_lamps(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured lamps and non-lamp devices are not offered."""
    configured = make_entry()
    configured.add_to_hass(hass)
    infos = [
        make_service_info(),
        make_service_info(address=OTHER_ADDRESS, name="Other", service_uuids=(NON_LAMP_SERVICE,)),
    ]
    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.config_flow.async_discovered_service_info",
        lambda hass: infos,
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_flow_picks_lamp_and_creates_entry(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user step lists discovered lamps and then asks for the keys."""
    infos = [
        make_service_info(),
        make_service_info(address=OTHER_ADDRESS, name="Other", service_uuids=(NON_LAMP_SERVICE,)),
    ]
    monkeypatch.setattr(
        "custom_components.dyson_lightcycle.config_flow.async_discovered_service_info",
        lambda hass: infos,
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    flow_id = result["flow_id"]

    # Non-lamp devices are not accepted by the address selector.
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(flow_id, {CONF_ADDRESS: OTHER_ADDRESS})
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_ADDRESS: ADDRESS})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "name": LAMP_NAME,
        "address": ADDRESS,
    }

    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ADDRESS] == ADDRESS
    assert result["data"][CONF_NAME] == LAMP_NAME
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED


async def test_bluetooth_advertisement_starts_flow(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    enable_bluetooth: None,
    flow_lamps: FlowLamps,
) -> None:
    """The manifest matcher turns an advertisement into a discovery flow."""

    def _domain_flows() -> list[Any]:
        return [
            flow for flow in hass.config_entries.flow.async_progress() if flow["handler"] == DOMAIN
        ]

    inject_bluetooth_service_info_bleak(hass, make_service_info())
    # Discovery flows are started as background tasks.
    await wait_until(lambda: len(_domain_flows()) == 1)
    flows = _domain_flows()
    assert len(flows) == 1
    flow = flows[0]
    assert flow["context"]["source"] == SOURCE_BLUETOOTH
    assert flow["step_id"] == "confirm"
    flow_id = flow["flow_id"]

    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == ADDRESS
    assert flow_lamps.lamps[0].connect_count == 1
    assert not flow_lamps.lamps[0].is_connected

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await wait_for_state(hass, LIGHT_ENTITY, "off")


async def test_reauth_flow_updates_keys_and_reloads(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Reauth validates new keys, updates the entry and reloads it."""
    # The lamp only accepts a new key; the entry still has the old one, so the
    # session fails authentication and asks for reauth on its own.
    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}
    entry = await setup_entry(hass)
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.lamps[0]

    def _reauth_flows() -> list[dict[str, Any]]:
        return [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN and flow["context"]["source"] == SOURCE_REAUTH
        ]

    await wait_until(lambda: isinstance(old_session.last_error, LampAuthError), timeout=10.0)
    await wait_until(lambda: len(_reauth_flows()) == 1, timeout=5.0)
    flow = _reauth_flows()[0]
    assert flow["step_id"] == "reauth_confirm"
    flow_id = flow["flow_id"]

    # Old key is rejected. The entry's session is paused meanwhile and resumed
    # afterwards; being rejected again it does not reopen the flow.
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
    failed_lamp = flow_lamps.lamps[1]
    assert not failed_lamp.is_connected
    attempts = failed_lamp.connect_count
    await asyncio.sleep(0.1)
    assert failed_lamp.connect_count == attempts
    assert [f["flow_id"] for f in _reauth_flows()] == [flow_id]
    assert old_session._task is not None and not old_session._task.done()

    # New key works.
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: NEW_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_LTK] == NEW_LTK
    assert entry.data[CONF_ACCOUNT_ID] == DEMO_ACCOUNT_ID
    assert entry.unique_id == ADDRESS
    validation_lamp = flow_lamps.lamps[2]
    assert not validation_lamp.is_connected

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    # The old session released its lamp; the reloaded session uses a new one.
    assert not old_lamp.is_connected
    assert flow_lamps.lamps[3].is_connected


async def test_reconfigure_flow_updates_keys(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Reconfigure changes either key, or keeps both when left empty."""
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    flow_id = result["flow_id"]

    # Malformed values are rejected before connecting.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: "nope", CONF_ACCOUNT_ID: "also-nope"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {
        CONF_LTK: "invalid_ltk",
        CONF_ACCOUNT_ID: "invalid_account",
    }
    lamps_before = len(flow_lamps.lamps)

    # Empty account keeps the stored one; new ltk is validated and stored.
    result = await _submit_and_wait(hass, flow_id, {CONF_LTK: NEW_LTK, CONF_ACCOUNT_ID: ""})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LTK] == NEW_LTK
    assert entry.data[CONF_ACCOUNT_ID] == DEMO_ACCOUNT_ID
    validation_lamp = flow_lamps.lamps[lamps_before]
    assert not validation_lamp.is_connected

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    # The reloaded session connected with a fresh lamp.
    assert flow_lamps.lamps[-1] is not validation_lamp
    assert flow_lamps.lamps[-1].is_connected

    # Now change only the account ID, keeping the stored ltk.
    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": NEW_ACCOUNT}
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    result = await _submit_and_wait(hass, flow_id, {CONF_LTK: "", CONF_ACCOUNT_ID: NEW_ACCOUNT})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LTK] == NEW_LTK
    assert entry.data[CONF_ACCOUNT_ID] == NEW_ACCOUNT
    await hass.async_block_till_done()
    await wait_for_state(hass, LIGHT_ENTITY, "off")

    # Both empty keeps both keys.
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    result = await _submit_and_wait(hass, flow_id, {CONF_LTK: "", CONF_ACCOUNT_ID: ""})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LTK] == NEW_LTK
    assert entry.data[CONF_ACCOUNT_ID] == NEW_ACCOUNT
    await hass.async_block_till_done()
    await wait_for_state(hass, LIGHT_ENTITY, "off")


async def test_reconfigure_wrong_key_shows_invalid_auth(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Reconfigure reports a rejected key on its own form."""
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    result = await _submit_and_wait(hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: ""})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_LTK] == DEMO_LTK
    assert entry.data[CONF_ACCOUNT_ID] == DEMO_ACCOUNT_ID
    assert not flow_lamps.lamps[-1].is_connected
    # The entry's own session was resumed and reconnects with the old keys.
    old_lamp = flow_lamps.lamps[0]
    await wait_until(
        lambda: entry.runtime_data.session.connected and old_lamp.is_connected,
        timeout=5.0,
    )
    assert flow_lamps.links["owner"] is old_lamp


async def test_flow_progress_timeout_uses_long_constant() -> None:
    """The config flow waits long enough for a proxy handshake."""
    assert _PRODUCTION_CONNECT_TIMEOUT >= 120


async def test_reauth_pauses_entry_session_and_resumes_on_failure(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed reauth stops the entry's session first and restarts it after."""
    # The lamp rejects the stored key, so the session asks for reauth itself.
    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}
    entry = await setup_entry(hass)
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.lamps[0]

    def _reauth_flows() -> list[dict[str, Any]]:
        return [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN and flow["context"]["source"] == SOURCE_REAUTH
        ]

    await wait_until(lambda: isinstance(old_session.last_error, LampAuthError), timeout=10.0)
    await wait_until(lambda: len(_reauth_flows()) == 1, timeout=5.0)
    flow_id = _reauth_flows()[0]["flow_id"]
    attempts_before = old_lamp.connect_count

    with caplog.at_level(logging.INFO, logger="custom_components.dyson_lightcycle"):
        caplog.clear()
        result = await _submit_and_wait(
            hass, flow_id, {CONF_LTK: DEMO_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "invalid_auth"}

        # The entry's own session was resumed and keeps trying.
        await wait_until(lambda: old_lamp.connect_count > attempts_before, timeout=5.0)
        assert old_session._task is not None and not old_session._task.done()
        await asyncio.sleep(0.05)

    validation_lamp = flow_lamps.lamps[1]
    assert validation_lamp is not old_lamp
    assert not validation_lamp.is_connected
    assert not flow_lamps.links["violations"]
    # The intentional pause must not look like a fault or a new reauth trigger.
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.dyson_lightcycle"
    ]
    assert not [message for message in messages if "unavailable" in message]
    assert [flow["flow_id"] for flow in _reauth_flows()] == [flow_id]
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_success_leaves_session_stopped_for_reload(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On success the old session stays stopped; the reload starts the new one."""
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.lamps[0]
    starts: list[bool] = []
    real_start = old_session.start

    def _spy_start() -> Any:
        starts.append(True)
        return real_start()

    monkeypatch.setattr(old_session, "start", _spy_start)

    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    result = await _submit_and_wait(
        hass, flow_id, {CONF_LTK: NEW_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # The old session was never restarted; it stays stopped for the reload.
    assert starts == []
    assert not old_session.connected
    assert not old_lamp.is_connected
    assert entry.data[CONF_LTK] == NEW_LTK

    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is not old_session
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    assert starts == []
    assert flow_lamps.lamps[-1].is_connected
    assert flow_lamps.links["owner"] is flow_lamps.lamps[-1]


async def test_dialog_closed_during_validation_resumes_entry_session(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Closing the dialog mid-validation restores the entry's session."""
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.lamps[0]
    assert old_lamp.is_connected

    # Any lamp built for the validation hangs until the dialog is closed.
    flow_lamps.kwargs = {"ltk": DEMO_LTK, "account_id": NEW_ACCOUNT}
    flow_lamps.lamp_class = HangingLamp
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    with caplog.at_level(logging.INFO, logger="custom_components.dyson_lightcycle"):
        caplog.clear()
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_LTK: "", CONF_ACCOUNT_ID: NEW_ACCOUNT}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await wait_until(lambda: len(flow_lamps.lamps) >= 2, timeout=5.0)
        hanging = flow_lamps.lamps[1]
        assert isinstance(hanging, HangingLamp)
        await asyncio.wait_for(hanging.connect_started.wait(), 5)
        # The entry's session was stopped before the temporary one connected.
        await wait_until(lambda: not old_session.connected and not old_lamp.is_connected)
        assert flow_lamps.links["owner"] is None

        hass.config_entries.flow.async_abort(flow_id)
        await hass.async_block_till_done()
        await wait_until(lambda: hanging.connect_cancelled)
        await wait_until(lambda: old_session.connected and old_lamp.is_connected, timeout=5.0)
        await wait_for_state(hass, LIGHT_ENTITY, "off")

    assert flow_lamps.links["owner"] is old_lamp
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.dyson_lightcycle"
    ]
    assert not [message for message in messages if "unavailable" in message]
    assert entry.data[CONF_ACCOUNT_ID] == DEMO_ACCOUNT_ID


async def test_dialog_closed_between_success_and_finish_resumes_entry_session(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    flow_lamps: FlowLamps,
) -> None:
    """Closing the dialog after a successful check restores the session too."""
    entry = await setup_entry(hass)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    old_session = entry.runtime_data.session
    old_lamp = flow_lamps.lamps[0]

    flow_lamps.kwargs = {"ltk": NEW_LTK, "account_id": DEMO_ACCOUNT_ID}
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
    )
    flow_id = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_LTK: NEW_LTK, CONF_ACCOUNT_ID: DEMO_ACCOUNT_ID}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    # Validation succeeded, but the flow result was not consumed yet: the
    # entry's session is still stopped.
    assert not old_session.connected
    assert not old_lamp.is_connected
    assert entry.data[CONF_LTK] == DEMO_LTK

    # The user closes the dialog before the entry gets updated.
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    await wait_until(lambda: old_session.connected and old_lamp.is_connected, timeout=5.0)
    await wait_for_state(hass, LIGHT_ENTITY, "off")
    assert flow_lamps.links["owner"] is old_lamp
    assert entry.data[CONF_LTK] == DEMO_LTK
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.session is old_session
