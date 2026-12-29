# Architecture

Home Assistant integration (domain `dyson_lightcycle`) for the Dyson Lightcycle
Morph. A Python port of the lamp code in `lightcycle-bridge`, without Matter.
Bluetooth goes through Home Assistant, so ESPHome proxies work.

## Layout and ownership

| Path | Owner |
| --- | --- |
| `custom_components/dyson_lightcycle/lib/` | lamp library, no Home Assistant or bleak imports |
| `tests/lib/`, `tests/mock_lamp.py`, `tests/__init__.py` | lamp library |
| `custom_components/dyson_lightcycle/*` (not `lib/`) | Home Assistant layer |
| `tests/ha/` | Home Assistant layer |

## Contract between the two

`lib/transport.py`

```python
class LampTransport(Protocol):
    @property
    def address(self) -> str: ...
    async def connect(self) -> None: ...            # aborts on task cancellation
    async def disconnect(self) -> None: ...         # idempotent; no disconnect callback
    async def discover_characteristics(self) -> dict[str, frozenset[str]]: ...
        # lower-case UUID -> bleak property names: "read", "write",
        # "write-without-response", "notify"
    async def read(self, uuid: str) -> bytes: ...
    async def write(self, uuid: str, data: bytes, response: bool) -> None: ...
    async def subscribe(self, uuid: str, callback: Callable[[bytes], None]) -> None: ...
    def on_disconnected(self, callback: Callable[[], None]) -> Callable[[], None]: ...
        # unexpected link loss only; returns an unsubscribe function
```

`lib/state.py`: frozen dataclass `LampState(on: bool, brightness: int 0-100,
kelvin: int, daylight: bool, auto_brightness: bool, movement: bool,
preset: str)` with `preset` one of `none`, `study`, `relax`, `precision`.

`lib/protocol.py`: `ProductInfo(product_type: str, firmware: str)`, `MIN_KELVIN`,
`MAX_KELVIN` and the wire codecs.

`lib/errors.py`: `LampError(Exception)`, `LampConnectionError(LampError)`,
`LampAuthError(LampError)`.

`lib/session.py`

```python
class LampSession:
    def __init__(self, *, name: str, transport: LampTransport, ltk: str,
                 account_id: str, timing: SessionTiming | None = None) -> None: ...
        # raises ValueError for a malformed ltk or account_id
    state: LampState
    connected: bool
    product_info: ProductInfo | None
    last_error: LampError | None
    def start(self) -> asyncio.Task[None]: ...       # idempotent; reconnects forever
    async def stop(self) -> None: ...                # always leaves the link closed
    async def wait_connected(self, timeout: float) -> None: ...
        # raises LampAuthError as soon as the key is rejected, otherwise
        # LampConnectionError on timeout
    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]: ...
        # state, connection or product info changed; returns an unsubscribe function
    async def set_power(self, on: bool) -> None: ...
    async def set_brightness(self, percent: float) -> None: ...
    async def set_kelvin(self, kelvin: int) -> None: ...
    async def set_auto_brightness(self, on: bool) -> None: ...
    async def set_movement(self, on: bool) -> None: ...
        # commands raise LampConnectionError when not connected or not delivered
```

`lib/cloud.py` (aiohttp, no Home Assistant imports)

```python
@dataclass(frozen=True)
class LoginResult:  token: str; account_id: str       # repr hides the token
@dataclass(frozen=True)
class CloudDevice:  serial: str; name: str; is_bluetooth_light: bool

class DysonCloud:
    def __init__(self, session: aiohttp.ClientSession, country: str) -> None: ...
    async def begin_login(self, email: str) -> str: ...          # challenge id; emails a code
    async def complete_login(self, email: str, password: str,
                             challenge_id: str, code: str) -> LoginResult: ...
    async def get_devices(self, token: str) -> list[CloudDevice]: ...
    async def fetch_ltk(self, serial: str, token: str) -> str: ...   # 32 lower-case hex
def normalize_serial(serial: str) -> str: ...   # compares cloud and advertised serials
```

Errors, in `lib/errors.py`: `CloudError(Exception)`, and its subclasses
`CloudAuthError` (email, password or code rejected), `CloudRateLimitError`
(`retry_after: int | None`, seconds) and `CloudDeviceNotFoundError` (lamp not
registered to the account). Every other failure is a plain `CloudError`.
`tests/mock_lamp.py`: `MockLamp(LampTransport)`, a simulated lamp that speaks the
real wire protocol, plus `DEMO_LTK` and `DEMO_ACCOUNT_ID`. Both test suites use it.

`lib` must be relocatable: relative imports only.

## Rules

- Connections are persistent: one per lamp.
- Lamp keys are secrets: never logged, never in diagnostics, tests or git.
- Dyson sign-in happens only while adding or changing a lamp. The email,
  password, code and token are never stored or logged. Keys for the account's
  other lamps stay in memory for an hour so they can be added without another
  sign-in.
- CCCD: never write the notify descriptor (0x2902) by hand. `bleak-esphome`
  already writes it inside `start_notify`, BlueZ forbids it, and bleak 3.0.2
  raises `ValueError`. Older projects describe a manual write; it is obsolete.
- The lamp drops back-to-back writes, so the session spaces them by 150 ms.

## Tests

`scripts/test.ps1 -Lane <name> [pytest args]` copies the working tree to the
Raspberry Pi and runs pytest in a container. It never contacts a real lamp.
