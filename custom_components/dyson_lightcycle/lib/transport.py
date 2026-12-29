"""BLE transport contract the lamp session talks to."""

from collections.abc import Callable
from typing import Protocol


class LampTransport(Protocol):
    """Minimal transport abstraction, implemented by BLE and the mock lamp."""

    @property
    def address(self) -> str: ...

    async def connect(self) -> None:
        """Connect to the lamp; must abort promptly on task cancellation."""
        ...

    async def disconnect(self) -> None:
        """Disconnect intentionally; idempotent, must not fire disconnect callbacks."""
        ...

    async def discover_characteristics(self) -> dict[str, frozenset[str]]:
        """Return lower-case UUID -> advertised GATT property names."""
        ...

    async def read(self, uuid: str) -> bytes: ...

    async def write(self, uuid: str, data: bytes, response: bool) -> None: ...

    async def subscribe(self, uuid: str, callback: Callable[[bytes], None]) -> None: ...

    def on_disconnected(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register for unexpected link loss; returns an unsubscribe function."""
        ...
