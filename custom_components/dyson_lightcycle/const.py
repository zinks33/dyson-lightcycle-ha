"""Constants for the Dyson Lightcycle integration."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

from .lib import SessionTiming

DOMAIN: Final = "dyson_lightcycle"

PLATFORMS: Final[list[Platform]] = [Platform.LIGHT, Platform.SWITCH]

MANUFACTURER: Final = "Dyson"
MODEL: Final = "Lightcycle Morph"
DEFAULT_NAME: Final = "Lightcycle Morph"

# 128-bit service UUID advertised by the lamp.
SERVICE_UUID: Final = "2dd10010-1c37-452d-8979-d1b4a787d0a4"

CONF_LTK: Final = "ltk"
CONF_ACCOUNT_ID: Final = "account_id"
CONF_NAME: Final = "name"
CONF_EMAIL: Final = "email"
CONF_PASSWORD: Final = "password"
CONF_COUNTRY: Final = "country"
CONF_CODE: Final = "code"
CONF_GO_BACK: Final = "go_back"

DEFAULT_COUNTRY: Final = "GB"

# How long keys of the account's other lamps stay usable after a sign-in.
CACHED_KEY_TTL: Final = 3600

# An abandoned sign-in flow (continued, never deleted, by the frontend) keeps
# its secrets at most this long.
SIGN_IN_SECRET_TIMEOUT: Final = 15 * 60

# How long the config flow waits for a temporary session to connect and
# authenticate. Through an ESPHome Bluetooth proxy a genuinely wrong key only
# surfaces after several rejected handshakes (60-100 s), so allow 120 s. The
# form shows a progress step meanwhile.
CONNECT_TIMEOUT: Final = 120.0

# LampSession timing override. Tests replace this with faster timings.
SESSION_TIMING: Final[SessionTiming | None] = None
