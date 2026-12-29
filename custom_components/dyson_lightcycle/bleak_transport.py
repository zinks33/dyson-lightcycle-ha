"""Bleak transport for the Dyson Lightcycle lamp.

Implements the lamp library's ``LampTransport`` protocol on top of Home
Assistant's Bluetooth stack, so local adapters and ESPHome proxies both work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .lib import LampConnectionError, LampTransport
from .lib.protocol import (
    CHAR_AUTH,
    CHAR_BRIGHTNESS_LM,
    CHAR_COLOR_TEMP,
    CHAR_POWER,
)

_LOGGER = logging.getLogger(__name__)

# The session already retries four times per reconnect cycle, so keep the
# per-call retry budget small.
MAX_ATTEMPTS = 2

# Without these characteristics the session cannot work. Missing ones usually
# mean a stale GATT service cache from an earlier connection.
_REQUIRED_CHARACTERISTICS = frozenset({CHAR_AUTH, CHAR_BRIGHTNESS_LM, CHAR_COLOR_TEMP, CHAR_POWER})

# Errors that mean the Bluetooth link failed.
_CONNECTION_ERRORS = (BleakError, TimeoutError, OSError, EOFError, BrokenPipeError)


def async_create_transport(hass: HomeAssistant, address: str, name: str) -> LampTransport:
    """Create the BLE transport for a lamp (replaced by tests)."""
    return BleakTransport(hass, address, name)


def _connection_error(err: BaseException, what: str) -> LampConnectionError:
    return LampConnectionError(f"{what} failed: {str(err) or type(err).__name__}")


def _own_cancellation() -> bool:
    """Return whether the current task was asked to cancel.

    A CancelledError raised by the BLE stack while our task is not being
    cancelled is a connection failure, not our cancellation.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class BleakTransport:
    """One-shot BLE connection to a lamp; a client is never reused."""

    def __init__(self, hass: HomeAssistant, address: str, name: str | None = None) -> None:
        self._hass = hass
        self._address = address
        self._name = name or address
        self._client: BleakClient | None = None
        # A client whose link dropped unexpectedly: still needs disconnect()
        # so bleak releases its (private) D-Bus connection.
        self._dropped_client: BleakClient | None = None
        self._cache_cleared = False
        self._disconnect_callbacks: list[Callable[[], None]] = []

    @property
    def address(self) -> str:
        """Address of the lamp."""
        return self._address

    @property
    def name(self) -> str:
        """Display name of the lamp."""
        return self._name

    # ------------------------------------------------------------------ connect

    async def connect(self) -> None:
        """Connect to the best available path to the lamp."""
        if self._client is not None or self._dropped_client is not None:
            # Never reuse a client; release whatever an earlier life left behind.
            await self.disconnect()

        # Resolve the device fresh before every connect so the bluetooth manager
        # can pick the best adapter or proxy for this attempt.
        ble_device = bluetooth.async_ble_device_from_address(
            self._hass, self._address.upper(), connectable=True
        )
        if ble_device is None:
            raise LampConnectionError(
                f"Lamp {self._name} ({self._address}) is not available over Bluetooth"
            )

        created: list[BleakClient] = []

        class _TrackedClient(BleakClientWithServiceCache):
            """Records the created client so a cancelled connect can release it.

            ``establish_connection`` creates the client internally. If the
            connect is cancelled midway, the reference lets us disconnect it
            instead of leaking a scarce connection slot (an ESPHome proxy only
            has three).
            """

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                created.append(self)

        def _on_disconnected(client: BleakClient) -> None:
            self._handle_disconnect(client)

        task = asyncio.ensure_future(
            establish_connection(
                _TrackedClient,
                ble_device,
                self._name,
                disconnected_callback=_on_disconnected,
                max_attempts=MAX_ATTEMPTS,
                use_services_cache=True,
            )
        )
        try:
            client = await task
        except asyncio.CancelledError as err:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            if not _own_cancellation():
                await self._release(created)
                raise LampConnectionError(
                    f"Connecting to {self._name} was cancelled by the Bluetooth stack"
                ) from err
            cleanup = asyncio.ensure_future(self._release(created))
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)
            raise
        except _CONNECTION_ERRORS as err:
            await self._release(created)
            raise _connection_error(err, f"Connecting to {self._name}") from err
        except BaseException:
            await self._release(created)
            raise

        if not client.is_connected:
            await self._release([client])
            raise LampConnectionError(f"Connection to {self._name} was lost during setup")
        self._client = client
        self._cache_cleared = False

    async def disconnect(self) -> None:
        """Disconnect intentionally; idempotent, never fires disconnect callbacks."""
        client, self._client = self._client, None
        dropped, self._dropped_client = self._dropped_client, None
        self._cache_cleared = False
        # The references are cleared first, so even a backend that fires the
        # disconnected callback for an intentional disconnect is ignored.
        for stale in (client, dropped):
            if stale is None:
                continue
            try:
                await stale.disconnect()
            except Exception as err:
                _LOGGER.debug("Disconnecting from %s failed: %s", self._name, err)

    @staticmethod
    async def _release(clients: list[BleakClient]) -> None:
        """Disconnect every client in ``clients``, swallowing errors."""
        for client in clients:
            try:
                await client.disconnect()
            except Exception as err:
                _LOGGER.debug("Releasing cancelled connection failed: %s", err)

    # -------------------------------------------------------------- discovery

    async def discover_characteristics(self) -> dict[str, frozenset[str]]:
        """Return lower-case UUID -> advertised GATT property names."""
        client = self._require_client()
        try:
            chars = self._collect_characteristics(client)
            if not _REQUIRED_CHARACTERISTICS.issubset(chars) and not self._cache_cleared:
                self._cache_cleared = True
                _LOGGER.debug(
                    "Lamp %s is missing required characteristics; clearing the GATT service cache",
                    self._name,
                )
                await self._clear_cache(client)
                chars = self._collect_characteristics(client)
        except asyncio.CancelledError as err:
            if _own_cancellation():
                raise
            raise _connection_error(err, f"Characteristic discovery on {self._name}") from err
        except _CONNECTION_ERRORS as err:
            raise _connection_error(err, f"Characteristic discovery on {self._name}") from err
        return chars

    @staticmethod
    def _collect_characteristics(client: BleakClient) -> dict[str, frozenset[str]]:
        chars: dict[str, frozenset[str]] = {}
        for service in client.services:
            for characteristic in service.characteristics:
                chars[characteristic.uuid.lower()] = frozenset(characteristic.properties)
        return chars

    async def _clear_cache(self, client: BleakClient) -> None:
        """Clear the GATT cache once.

        bleak 3.x moved cache clearing to the backend; the retry connector's
        ``BleakClientWithServiceCache.clear_cache`` is a no-op shim there and
        returns False, so fall back to the backend in that case.
        """
        clear = getattr(client, "clear_cache", None)
        if callable(clear):
            try:
                result = await clear()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug("clear_cache on %s failed: %s", self._name, err)
                result = False
            if result is not False:
                return
        backend = getattr(client, "_backend", None)
        backend_clear = getattr(backend, "clear_cache", None)
        if callable(backend_clear):
            try:
                await backend_clear()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug("Backend clear_cache on %s failed: %s", self._name, err)

    # ------------------------------------------------------------- GATT access

    async def read(self, uuid: str) -> bytes:
        """Read a characteristic."""
        client = self._require_client()
        try:
            data = await client.read_gatt_char(uuid.lower())
        except asyncio.CancelledError as err:
            if _own_cancellation():
                raise
            raise _connection_error(err, f"Reading {uuid} from {self._name}") from err
        except _CONNECTION_ERRORS as err:
            raise _connection_error(err, f"Reading {uuid} from {self._name}") from err
        return bytes(data)

    async def write(self, uuid: str, data: bytes, response: bool) -> None:
        """Write a characteristic.

        The caller chooses the write mode from the advertised properties; most
        lamp characteristics are write-without-response only, which through a
        proxy is fire-and-forget.
        """
        client = self._require_client()
        try:
            await client.write_gatt_char(uuid.lower(), data, response=response)
        except asyncio.CancelledError as err:
            if _own_cancellation():
                raise
            raise _connection_error(err, f"Writing {uuid} to {self._name}") from err
        except _CONNECTION_ERRORS as err:
            raise _connection_error(err, f"Writing {uuid} to {self._name}") from err

    async def subscribe(self, uuid: str, callback: Callable[[bytes], None]) -> None:
        """Subscribe to notifications; bleak writes the CCCD itself."""
        client = self._require_client()

        def _on_notify(_characteristic: Any, data: bytearray) -> None:
            callback(bytes(data))

        try:
            await client.start_notify(uuid.lower(), _on_notify)
        except asyncio.CancelledError as err:
            if _own_cancellation():
                raise
            raise _connection_error(err, f"Subscribing to {uuid} on {self._name}") from err
        except _CONNECTION_ERRORS as err:
            raise _connection_error(err, f"Subscribing to {uuid} on {self._name}") from err

    # -------------------------------------------------------------- disconnect

    def on_disconnected(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register for unexpected link loss; returns an unsubscribe callable."""
        self._disconnect_callbacks.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._disconnect_callbacks.remove(callback)

        return unsubscribe

    def _handle_disconnect(self, client: BleakClient) -> None:
        if client is not self._client:
            # A stale client from an earlier connection (or an intentional
            # disconnect) must never look like a link loss of the current one.
            return
        # Keep the dropped client: bleak 3.0.2 leaks its D-Bus connection on
        # link loss unless disconnect() is called on it later.
        self._client = None
        self._dropped_client = client
        self._cache_cleared = False
        for callback in list(self._disconnect_callbacks):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Disconnect listener for %s failed", self._name)

    def _require_client(self) -> BleakClient:
        client = self._client
        if client is None:
            raise LampConnectionError(f"Not connected to {self._name}")
        return client
