from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address

type HostAddress = IPv4Address | IPv6Address


class AuthFailure(StrEnum):
    REQUIRED = "AUTHENTICATION_REQUIRED"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    INVALID_TOKEN = "INVALID_TOKEN"
    EXPIRED_TOKEN = "TOKEN_EXPIRED"
    REVOKED_TOKEN = "TOKEN_REVOKED"
    INVALID_CURRENT_PASSWORD = "INVALID_CURRENT_PASSWORD"
    UNCHANGED_PASSWORD = "UNCHANGED_PASSWORD"
    RATE_LIMITED = "RATE_LIMIT_EXCEEDED"


class AuthenticationError(ValueError):
    def __init__(self, reason: AuthFailure, *, retry_after: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.retry_after = retry_after


class AuthenticationUnavailableError(RuntimeError):
    """O ambiente não pode processar a autenticação com segurança."""
