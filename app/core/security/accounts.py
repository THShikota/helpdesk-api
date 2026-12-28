import hmac

from pydantic import SecretBytes

from app.core.config import Settings
from app.core.security.config import SecurityConfigurationError, decode_secret
from app.domain.identity import canonical_email


class AccountKeys:
    def __init__(self, settings: Settings) -> None:
        if settings.account_hmac_key is None:
            raise SecurityConfigurationError("A chave HMAC atual está ausente.")
        self._current = SecretBytes(decode_secret("ACCOUNT_HMAC_KEY", settings.account_hmac_key))
        previous = settings.account_hmac_previous_key
        self._previous = (
            SecretBytes(decode_secret("ACCOUNT_HMAC_PREVIOUS_KEY", previous))
            if previous is not None
            else None
        )

    def current(self, email: str) -> str:
        """Identificador para novas gravações."""
        return self._digest(self._current, canonical_email(email).encode("utf-8"))

    def candidates(self, email: str) -> tuple[str, ...]:
        """Identificadores para consulta, com a chave atual em primeiro lugar."""
        canonical = canonical_email(email).encode("utf-8")
        current = self._digest(self._current, canonical)
        if self._previous is None:
            return (current,)
        previous = self._digest(self._previous, canonical)
        return (current,) if previous == current else (current, previous)

    @staticmethod
    def _digest(key: SecretBytes, email: bytes) -> str:
        return hmac.digest(key.get_secret_value(), email, "sha256").hex()
