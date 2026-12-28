from dataclasses import dataclass
from functools import cache
from secrets import token_urlsafe

from pwdlib.exceptions import HashVerificationError
from pwdlib.hashers.argon2 import Argon2Hasher

from app.core.security.config import (
    ARGON2_MEMORY_KIB,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
)

_ARGON2 = Argon2Hasher(
    memory_cost=ARGON2_MEMORY_KIB,
    time_cost=ARGON2_TIME_COST,
    parallelism=ARGON2_PARALLELISM,
)


def validate_new_password(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH or password.isspace():
        raise ValueError(
            f"A senha deve ter de {MIN_PASSWORD_LENGTH} a {MAX_PASSWORD_LENGTH} caracteres "
            "e conteúdo não vazio."
        )


@cache
def _dummy_hash() -> str:
    return _ARGON2.hash(token_urlsafe(32))


@dataclass(frozen=True, slots=True)
class PasswordVerification:
    valid: bool
    needs_rehash: bool = False


class Passwords:
    def prepare_dummy(self) -> None:
        _dummy_hash()

    def hash(self, password: str) -> str:
        validate_new_password(password)
        try:
            return _ARGON2.hash(password)
        except UnicodeEncodeError:
            raise ValueError("A senha contém texto Unicode inválido.") from None

    def check(self, password: str, stored_hash: str | None) -> PasswordVerification:
        try:
            if stored_hash is not None and _ARGON2.identify(stored_hash):
                try:
                    if _ARGON2.verify(password, stored_hash):
                        return PasswordVerification(True, _ARGON2.check_needs_rehash(stored_hash))
                except HashVerificationError:
                    pass
                else:
                    return PasswordVerification(False)

            # Igualar o trabalho de verificação quando não há hash utilizável.
            _ARGON2.verify(password, _dummy_hash())
        except UnicodeEncodeError:
            return PasswordVerification(False)
        return PasswordVerification(False)

    def verify(self, password: str, stored_hash: str | None) -> bool:
        return self.check(password, stored_hash).valid


PASSWORD_HASH = Passwords()
