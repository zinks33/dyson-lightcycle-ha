"""Exceptions raised by the Dyson Lightcycle lamp library."""


class LampError(Exception):
    """Base class for lamp errors."""


class LampConnectionError(LampError):
    """The lamp link failed, timed out or was not available."""


class LampAuthError(LampError):
    """The lamp rejected or ignored the LTK handshake."""
