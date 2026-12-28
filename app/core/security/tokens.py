import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from pydantic import SecretBytes

from app.core.config import Settings
from app.core.security.config import (
    JWT_ALGORITHM,
    JWT_LIFETIME_SECONDS,
    SecurityConfigurationError,
    decode_secret,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SECOND = timedelta(seconds=1)
_MAX_EPOCH = (datetime.max.replace(tzinfo=UTC) - _EPOCH) // _SECOND
_MAX_USER_ID = 2**63 - 1
_MAX_TOKEN_VERSION = 2**31 - 1
_SUBJECT = re.compile(r"[1-9][0-9]{0,18}")
_CLAIMS = ("sub", "iat", "exp", "ver", "iss", "aud")


class InvalidTokenError(ValueError):
    code = "INVALID_TOKEN"

    def __init__(self) -> None:
        super().__init__("Token inválido.")


class ExpiredTokenError(ValueError):
    code = "TOKEN_EXPIRED"

    def __init__(self) -> None:
        super().__init__("Token expirado.")


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    user_id: int
    token_version: int
    issued_at: int
    expires_at: int


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AccessTokens:
    def __init__(self, settings: Settings, *, clock: Callable[[], datetime] = _utc_now) -> None:
        if (
            settings.jwt_secret is None
            or settings.jwt_issuer is None
            or settings.jwt_audience is None
        ):
            raise SecurityConfigurationError("A configuração JWT está ausente.")
        self._key = SecretBytes(decode_secret("JWT_SECRET", settings.jwt_secret))
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience
        self._clock = clock

    def _now(self) -> int:
        instant = self._clock()
        if instant.utcoffset() is None:
            raise ValueError("O relógio JWT exige um instante com fuso horário.")
        return (instant - _EPOCH) // _SECOND

    def issue(self, user_id: int, token_version: int) -> str:
        if type(user_id) is not int or not 1 <= user_id <= _MAX_USER_ID:
            raise ValueError("Identificador de usuário inválido.")
        if type(token_version) is not int or not 1 <= token_version <= _MAX_TOKEN_VERSION:
            raise ValueError("Versão de token inválida.")

        now = self._now()
        expires_at = now + JWT_LIFETIME_SECONDS
        if now < 0 or expires_at > _MAX_EPOCH:
            raise ValueError("O instante de emissão está fora da faixa JWT.")
        return jwt.encode(
            {
                "sub": str(user_id),
                "iat": now,
                "exp": expires_at,
                "ver": token_version,
                "iss": self._issuer,
                "aud": self._audience,
            },
            self._key.get_secret_value(),
            algorithm=JWT_ALGORITHM,
        )

    def validate(self, token: str) -> AccessTokenClaims:
        try:
            # Os tempos são validados abaixo com um único instante do relógio injetado.
            claims = jwt.decode(
                token,
                self._key.get_secret_value(),
                algorithms=[JWT_ALGORITHM],
                issuer=self._issuer,
                audience=self._audience,
                options={
                    "require": list(_CLAIMS),
                    "strict_aud": True,
                    "verify_iat": False,
                    "verify_exp": False,
                    "verify_nbf": False,
                },
            )
        except (jwt.InvalidTokenError, UnicodeEncodeError):
            raise InvalidTokenError() from None

        subject, version = claims["sub"], claims["ver"]
        issued_at, expires_at = claims["iat"], claims["exp"]
        if not isinstance(subject, str) or not _SUBJECT.fullmatch(subject):
            raise InvalidTokenError()
        user_id = int(subject)
        if (
            user_id > _MAX_USER_ID
            or type(version) is not int
            or not 1 <= version <= _MAX_TOKEN_VERSION
        ):
            raise InvalidTokenError()

        now = self._now()
        if (
            type(issued_at) is not int
            or type(expires_at) is not int
            or not 0 <= issued_at <= now
            or expires_at != issued_at + JWT_LIFETIME_SECONDS
            or expires_at > _MAX_EPOCH
        ):
            raise InvalidTokenError()
        if "nbf" in claims:
            not_before = claims["nbf"]
            if type(not_before) is not int or not 0 <= not_before <= min(now, _MAX_EPOCH):
                raise InvalidTokenError()
        if now >= expires_at:
            raise ExpiredTokenError()
        return AccessTokenClaims(user_id, version, issued_at, expires_at)
