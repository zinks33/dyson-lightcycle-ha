"""Exceptions raised by the Dyson Lightcycle lamp library."""


class LampError(Exception):
    """Base class for lamp errors."""


class LampConnectionError(LampError):
    """The lamp link failed, timed out or was not available."""


class LampAuthError(LampError):
    """The lamp rejected or ignored the LTK handshake."""


class CloudError(Exception):
    """Base class for Dyson cloud API errors."""


class CloudAuthError(CloudError):
    """Dyson rejected the email, password or one-time code."""


class CloudDeviceNotFoundError(CloudError):
    """The lamp is not registered to this Dyson account."""


class CloudRateLimitError(CloudError):
    """Dyson is rate limiting requests from this network."""

    def __init__(
        self,
        retry_after: int | None = None,
        message: str | None = None,
    ) -> None:
        self.retry_after = retry_after
        if message is None:
            if retry_after is None:
                wait = "Dyson did not say for how long; leave it at least an hour"
            else:
                wait = f"Dyson asks to wait {retry_after} seconds"
            message = (
                "Dyson is rate limiting requests from this network (HTTP 429). "
                f"{wait} before trying again."
            )
        super().__init__(message)
