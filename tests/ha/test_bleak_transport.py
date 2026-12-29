"""Tests for the bleak transport using a fake BleakClient."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pytest
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakAbortedError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.bluetooth import generate_ble_device

from custom_components.dyson_lightcycle import bleak_transport as bt
from custom_components.dyson_lightcycle.lib import LampConnectionError
from custom_components.dyson_lightcycle.lib.protocol import (
    CHAR_AUTH,
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_POWER,
    CHAR_WRITE_ATTR,
)

ADDRESS = "aa:bb:cc:dd:ee:ff"
NAME = "Dyson Lightcycle"
BLE_DEVICE = generate_ble_device(address=ADDRESS.upper(), name=NAME)


@dataclass
class FakeCharacteristic:
    uuid: str
    properties: set[str]


@dataclass
class FakeService:
    characteristics: list[FakeCharacteristic]


def lamp_services() -> list[FakeService]:
    return [
        FakeService(
            [
                FakeCharacteristic(CHAR_AUTH.upper(), {"write-without-response", "notify"}),
                FakeCharacteristic(CHAR_POWER, {"read", "write-without-response", "notify"}),
                FakeCharacteristic(CHAR_BRIGHTNESS_LM, {"read", "notify"}),
                FakeCharacteristic(CHAR_COLOR_TEMP, {"read", "notify"}),
            ]
        )
    ]


class FakeBleakClient:
    """In-memory stand-in for BleakClientWithServiceCache."""

    instances: ClassVar[list[FakeBleakClient]] = []

    def __init__(
        self,
        device: Any,
        disconnected_callback: Any = None,
        pair: bool = False,
        _is_retry_client: bool = False,
        **kwargs: Any,
    ) -> None:
        self.device = device
        self.disconnected_callback = disconnected_callback
        self.is_retry_client = _is_retry_client
        self.connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.clear_cache_calls = 0
        self.services_list: list[FakeService] = lamp_services()
        self.reads: list[str] = []
        self.writes: list[tuple[str, bytes, bool | None]] = []
        self.notifications: dict[str, Any] = {}
        self.call_order: list[str] = []
        self.read_result = b"\x01\x02"
        self.read_error: BaseException | None = None
        self.write_error: BaseException | None = None
        self.notify_error: BaseException | None = None
        self.services_error: BaseException | None = None
        FakeBleakClient.instances.append(self)

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def services(self) -> list[FakeService]:
        if self.services_error is not None:
            raise self.services_error
        return self.services_list

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False

    async def clear_cache(self) -> bool:
        self.clear_cache_calls += 1
        return True

    async def read_gatt_char(self, uuid: str) -> bytearray:
        self.reads.append(uuid)
        if self.read_error is not None:
            raise self.read_error
        return bytearray(self.read_result)

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool | None = None) -> None:
        self.writes.append((uuid, bytes(data), response))
        if self.write_error is not None:
            raise self.write_error

    async def start_notify(self, uuid: str, callback: Any) -> None:
        self.notifications[uuid] = callback
        if self.notify_error is not None:
            raise self.notify_error


class FakeEstablish:
    """Replacement for bleak_retry_connector.establish_connection."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.error_after_client: BaseException | None = None
        self.hang = False
        self.cancel_from_stack = False
        self.leave_disconnected = False
        self.cancel_started = asyncio.Event()
        self.created: list[FakeBleakClient] = []

    async def __call__(
        self,
        client_class: type[FakeBleakClient],
        device: Any,
        name: str,
        *,
        disconnected_callback: Any = None,
        max_attempts: int = 4,
        use_services_cache: bool = True,
        **kwargs: Any,
    ) -> FakeBleakClient:
        self.calls.append(
            {
                "client_class": client_class,
                "device": device,
                "name": name,
                "disconnected_callback": disconnected_callback,
                "max_attempts": max_attempts,
                "use_services_cache": use_services_cache,
                "kwargs": kwargs,
            }
        )
        if self.error is not None:
            raise self.error
        client = client_class(
            device,
            disconnected_callback=disconnected_callback,
            pair=False,
            _is_retry_client=True,
        )
        self.created.append(client)
        if self.error_after_client is not None:
            raise self.error_after_client
        if self.cancel_from_stack:
            raise asyncio.CancelledError
        if self.hang:
            self.cancel_started.set()
            await asyncio.Event().wait()
        if not self.leave_disconnected:
            client.connected = True
        return client


@dataclass
class TransportEnv:
    transport: bt.BleakTransport
    establish: FakeEstablish
    lookups: list[tuple[Any, str, bool]] = field(default_factory=list)
    ble_device: Any = BLE_DEVICE

    @property
    def client(self) -> FakeBleakClient:
        assert self.transport._client is not None
        return self.transport._client  # type: ignore[return-value]


@pytest.fixture
def env(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> TransportEnv:
    """Patch bleak and the bluetooth manager, return a transport."""
    FakeBleakClient.instances.clear()
    establish = FakeEstablish()
    lookups: list[tuple[Any, str, bool]] = []

    def _lookup(hass_arg: Any, address: str, connectable: bool = True) -> Any:
        lookups.append((hass_arg, address, connectable))
        return environment.ble_device

    monkeypatch.setattr(bt, "BleakClientWithServiceCache", FakeBleakClient)
    monkeypatch.setattr(bt, "establish_connection", establish)
    monkeypatch.setattr(bt.bluetooth, "async_ble_device_from_address", _lookup)
    environment = TransportEnv(
        transport=bt.BleakTransport(hass, ADDRESS, NAME),
        establish=establish,
        lookups=lookups,
    )
    return environment


async def test_connect_resolves_fresh_device_and_never_reuses_client(
    env: TransportEnv,
) -> None:
    """Each connect resolves a new BLEDevice and creates a new client."""
    await env.transport.connect()
    first = env.client

    assert env.lookups == [(env.transport._hass, ADDRESS.upper(), True)]
    assert len(env.establish.calls) == 1
    call = env.establish.calls[0]
    assert call["device"] is BLE_DEVICE
    assert call["name"] == NAME
    assert call["max_attempts"] == 2
    assert call["use_services_cache"] is True
    assert callable(call["disconnected_callback"])
    assert issubclass(call["client_class"], FakeBleakClient)
    assert call["client_class"] is not FakeBleakClient  # tracked subclass
    assert first.is_retry_client
    assert env.transport.address == ADDRESS
    assert env.transport.name == NAME

    await env.transport.disconnect()
    await env.transport.connect()
    second = env.client
    assert len(env.lookups) == 2
    assert len(env.establish.calls) == 2
    assert second is not first
    assert first.disconnect_calls == 1

    # Calling connect while already connected releases the old client first.
    await env.transport.connect()
    third = env.client
    assert second.disconnect_calls == 1
    assert third is not second


async def test_connect_without_ble_device_raises(env: TransportEnv) -> None:
    """No advertised device means LampConnectionError before connecting."""
    env.ble_device = None
    with pytest.raises(LampConnectionError, match="not available"):
        await env.transport.connect()
    assert env.establish.calls == []
    assert env.transport._client is None
    assert env.lookups == [(env.transport._hass, ADDRESS.upper(), True)]


@pytest.mark.parametrize(
    "error",
    [
        BleakError("bleak boom"),
        TimeoutError("timed out"),
        BleakNotFoundError("not found"),
        BleakOutOfConnectionSlotsError("no slots"),
        BleakAbortedError("aborted"),
        OSError("no adapter"),
    ],
)
async def test_connect_error_mapping(env: TransportEnv, error: BaseException) -> None:
    """Bleak, timeout and retry-connector errors become LampConnectionError."""
    env.establish.error = error
    with pytest.raises(LampConnectionError):
        await env.transport.connect()
    assert env.transport._client is None


async def test_connect_error_after_client_created_releases_client(
    env: TransportEnv,
) -> None:
    """A client created before a failed connect is disconnected, not leaked."""
    env.establish.error_after_client = BleakError("connect failed")
    with pytest.raises(LampConnectionError, match="connect failed"):
        await env.transport.connect()
    assert len(env.establish.created) == 1
    assert env.establish.created[0].disconnect_calls == 1
    assert env.transport._client is None


async def test_connect_checks_is_connected_after_establish(env: TransportEnv) -> None:
    """A client that is not connected when establish returns is rejected."""
    env.establish.leave_disconnected = True
    with pytest.raises(LampConnectionError, match="lost during setup"):
        await env.transport.connect()
    assert env.establish.created[0].disconnect_calls == 1
    assert env.transport._client is None


async def test_cancellation_mid_connect_releases_client(env: TransportEnv) -> None:
    """Cancelling connect midway disconnects the client and leaks no slot."""
    env.establish.hang = True
    task = asyncio.create_task(env.transport.connect())
    await asyncio.wait_for(env.establish.cancel_started.wait(), 5)
    await asyncio.sleep(0)
    assert len(env.establish.created) == 1
    client = env.establish.created[0]
    assert client.disconnect_calls == 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.disconnect_calls == 1
    assert env.transport._client is None

    # A later connect uses a fresh client and works.
    env.establish.hang = False
    await env.transport.connect()
    assert env.client is not client
    assert env.client.is_connected


async def test_stack_cancelled_error_becomes_connection_error(
    env: TransportEnv,
) -> None:
    """A CancelledError from the stack while we are not cancelling is an error."""
    env.establish.cancel_from_stack = True
    with pytest.raises(LampConnectionError, match="cancelled by the Bluetooth stack"):
        await env.transport.connect()
    assert env.establish.created[0].disconnect_calls == 1
    assert env.transport._client is None

    # Same for a GATT operation: our task is not being cancelled.
    env.establish.cancel_from_stack = False
    await env.transport.connect()
    env.client.read_error = asyncio.CancelledError()
    with pytest.raises(LampConnectionError, match=r"(?i)cancelled"):
        await env.transport.read(CHAR_POWER)
    env.client.write_error = asyncio.CancelledError()
    with pytest.raises(LampConnectionError, match=r"(?i)cancelled"):
        await env.transport.write(CHAR_POWER, b"\x01", False)
    env.client.notify_error = asyncio.CancelledError()
    with pytest.raises(LampConnectionError, match=r"(?i)cancelled"):
        await env.transport.subscribe(CHAR_POWER, lambda data: None)


async def test_discover_characteristics(env: TransportEnv) -> None:
    """Characteristics are returned with lower-case UUIDs and property names."""
    await env.transport.connect()
    chars = await env.transport.discover_characteristics()
    assert set(chars) == {CHAR_AUTH, CHAR_POWER, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP}
    assert all(isinstance(uuid, str) and uuid == uuid.lower() for uuid in chars)
    assert chars[CHAR_POWER] == frozenset({"read", "write-without-response", "notify"})
    assert chars[CHAR_AUTH] == frozenset({"write-without-response", "notify"})
    assert env.client.clear_cache_calls == 0


async def test_discover_missing_characteristics_clears_cache_once(
    env: TransportEnv,
) -> None:
    """A stale service list triggers exactly one cache clear per connection."""
    await env.transport.connect()
    client = env.client
    client.services_list = [FakeService([FakeCharacteristic(CHAR_WRITE_ATTR, {"notify"})])]
    chars = await env.transport.discover_characteristics()
    assert set(chars) == {CHAR_WRITE_ATTR}
    assert client.clear_cache_calls == 1

    # Same connection, second discovery: no second clear.
    await env.transport.discover_characteristics()
    assert client.clear_cache_calls == 1

    # A new connection gets its own single clear.
    await env.transport.disconnect()
    await env.transport.connect()
    new_client = env.client
    new_client.services_list = client.services_list
    await env.transport.discover_characteristics()
    assert new_client.clear_cache_calls == 1
    await env.transport.discover_characteristics()
    assert new_client.clear_cache_calls == 1
    assert client.clear_cache_calls == 1


async def test_discover_falls_back_to_backend_cache_clear(
    env: TransportEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bleak 3.x shim returns False; the backend clear is used instead."""
    monkeypatch.setattr(bt, "BleakClientWithServiceCache", FakeBleakClient)

    class ShimClient(FakeBleakClient):
        backend_clears = 0

        class _Backend:
            def __init__(self) -> None:
                self.clears = 0

            async def clear_cache(self) -> bool:
                self.clears += 1
                return True

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._backend = ShimClient._Backend()

        async def clear_cache(self) -> bool:
            self.clear_cache_calls += 1
            return False

    monkeypatch.setattr(bt, "BleakClientWithServiceCache", ShimClient)
    await env.transport.connect()
    client = env.client
    client.services_list = []
    await env.transport.discover_characteristics()
    assert client.clear_cache_calls == 1
    assert client._backend.clears == 1  # type: ignore[attr-defined]


async def test_discover_error_mapping(env: TransportEnv) -> None:
    """Discovery failures become LampConnectionError."""
    with pytest.raises(LampConnectionError, match="Not connected"):
        await env.transport.discover_characteristics()
    await env.transport.connect()
    env.client.services_error = BleakError("Service Discovery has not been performed")
    with pytest.raises(LampConnectionError, match="Characteristic discovery"):
        await env.transport.discover_characteristics()


async def test_gatt_read_write_subscribe(env: TransportEnv) -> None:
    """GATT operations pass through with lower-case UUIDs and write mode."""
    await env.transport.connect()
    client = env.client

    assert await env.transport.read(CHAR_POWER.upper()) == b"\x01\x02"
    assert client.reads == [CHAR_POWER]

    await env.transport.write(CHAR_BRIGHTNESS_LM.upper(), b"\x26\x02", False)
    await env.transport.write(CHAR_COLOR_TEMP, b"\xa0\x0f", True)
    assert client.writes == [
        (CHAR_BRIGHTNESS_LM, b"\x26\x02", False),
        (CHAR_COLOR_TEMP, b"\xa0\x0f", True),
    ]

    received: list[bytes] = []
    await env.transport.subscribe(CHAR_AUTH.upper(), received.append)
    assert set(client.notifications) == {CHAR_AUTH}
    # No CCCD (0x2902) write was made by the transport.
    assert all(uuid != "00002902-0000-1000-8000-00805f9b34fb" for uuid, _, _ in client.writes)
    handler = client.notifications[CHAR_AUTH]
    handler(object(), bytearray(b"\x04\x05"))
    assert received == [b"\x04\x05"]


@pytest.mark.parametrize("operation", ["read", "write", "subscribe"])
@pytest.mark.parametrize(
    "error", [BleakError("gatt boom"), TimeoutError("slow"), BleakAbortedError("x")]
)
async def test_gatt_error_mapping(env: TransportEnv, operation: str, error: BaseException) -> None:
    """GATT errors become LampConnectionError."""
    await env.transport.connect()
    client = env.client
    if operation == "read":
        client.read_error = error
        call = env.transport.read(CHAR_POWER)
    elif operation == "write":
        client.write_error = error
        call = env.transport.write(CHAR_POWER, b"\x00", False)
    else:
        client.notify_error = error
        call = env.transport.subscribe(CHAR_POWER, lambda data: None)
    with pytest.raises(LampConnectionError):
        await call


async def test_gatt_ops_when_disconnected(env: TransportEnv) -> None:
    """All GATT operations fail cleanly when there is no client."""
    with pytest.raises(LampConnectionError, match="Not connected"):
        await env.transport.read(CHAR_POWER)
    with pytest.raises(LampConnectionError, match="Not connected"):
        await env.transport.write(CHAR_POWER, b"\x00", False)
    with pytest.raises(LampConnectionError, match="Not connected"):
        await env.transport.subscribe(CHAR_POWER, lambda data: None)


async def test_disconnect_callback_identity_and_idempotency(
    env: TransportEnv,
) -> None:
    """Only the current client's unexpected loss fires callbacks."""
    fired: list[int] = []
    unsubscribe = env.transport.on_disconnected(lambda: fired.append(1))
    second: list[int] = []
    unsubscribe_second = env.transport.on_disconnected(lambda: second.append(1))

    await env.transport.connect()
    first = env.client
    assert fired == []

    # Intentional disconnect: idempotent and no callback even if the backend
    # fires the callback during disconnect.
    await env.transport.disconnect()
    assert first.disconnect_calls == 1
    first.disconnected_callback(first)
    assert fired == []
    await env.transport.disconnect()
    assert first.disconnect_calls == 1

    # New connection; a late callback from the old client is ignored.
    await env.transport.connect()
    current = env.client
    assert current is not first
    first.disconnected_callback(first)
    assert fired == []
    await env.transport.read(CHAR_POWER)  # still connected

    # Current client's unexpected loss fires callbacks exactly once.
    current.disconnected_callback(current)
    assert fired == [1]
    assert second == [1]
    current.disconnected_callback(current)
    assert fired == [1]
    assert env.transport._client is None
    with pytest.raises(LampConnectionError):
        await env.transport.read(CHAR_POWER)

    # Unsubscribed callbacks are not called.
    await env.transport.connect()
    unsubscribe_second()
    env.client.disconnected_callback(env.client)
    assert fired == [1, 1]
    assert second == [1]
    unsubscribe()
    await env.transport.connect()
    env.client.disconnected_callback(env.client)
    assert fired == [1, 1]


async def test_dropped_client_is_closed_on_disconnect(env: TransportEnv) -> None:
    """A client lost to link loss is still closed, releasing its D-Bus connection."""
    fired: list[int] = []
    env.transport.on_disconnected(lambda: fired.append(1))
    await env.transport.connect()
    client = env.client

    # Unexpected link loss: the callback fires but the client is not closed yet.
    client.disconnected_callback(client)
    assert fired == [1]
    assert env.transport._client is None
    assert client.disconnect_calls == 0

    # disconnect() must close the dropped client, without firing callbacks.
    await env.transport.disconnect()
    assert client.disconnect_calls == 1
    assert fired == [1]
    # Idempotent: a second disconnect does nothing.
    await env.transport.disconnect()
    assert client.disconnect_calls == 1
    assert fired == [1]


async def test_connect_closes_dropped_client_before_new_connection(
    env: TransportEnv,
) -> None:
    """connect() releases a client that was lost earlier before reconnecting."""
    await env.transport.connect()
    dropped = env.client
    dropped.disconnected_callback(dropped)
    assert dropped.disconnect_calls == 0

    await env.transport.connect()
    assert dropped.disconnect_calls == 1
    current = env.client
    assert current is not dropped
    assert current.is_connected

    await env.transport.disconnect()
    assert current.disconnect_calls == 1
    assert dropped.disconnect_calls == 1


async def test_dropped_client_closed_when_disconnect_raises(
    env: TransportEnv,
) -> None:
    """A failing disconnect of the live client still closes the dropped one."""
    await env.transport.connect()
    live = env.client
    live.disconnected_callback(live)
    dropped, live = live, None

    await env.transport.connect()
    live = env.client
    # Break disconnect of the live client; the dropped one was already closed
    # by connect(), so now drop the live one and make its disconnect raise.
    live.disconnected_callback(live)

    async def failing_disconnect() -> None:
        raise BleakError("disconnect failed")

    live.disconnect = failing_disconnect  # type: ignore[method-assign]
    await env.transport.disconnect()  # must not raise
    assert dropped.disconnect_calls == 1
    assert env.transport._client is None
    assert env.transport._dropped_client is None
