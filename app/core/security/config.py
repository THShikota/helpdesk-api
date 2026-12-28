from base64 import b64decode, urlsafe_b64encode
from typing import Final

from pydantic import SecretStr

MIN_SECRET_BYTES: Final = 32
JWT_ALGORITHM: Final = "HS256"
JWT_LIFETIME_SECONDS: Final = 30 * 60
ARGON2_MEMORY_KIB: Final = 64 * 1024
ARGON2_TIME_COST: Final = 3
ARGON2_PARALLELISM: Final = 4
MIN_PASSWORD_LENGTH: Final = 15
MAX_PASSWORD_LENGTH: Final = 128


class SecurityConfigurationError(RuntimeError):
    """Uma operação de segurança não dispõe da configuração exigida."""


def decode_secret(name: str, secret: SecretStr) -> bytes:
    value = secret.get_secret_value()
    message = f"{name} deve usar Base64url canônico sem padding."
    try:
        material = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        # binascii.Error também é um ValueError.
        raise ValueError(message) from None
    if urlsafe_b64encode(material).decode("ascii").rstrip("=") != value:
        raise ValueError(message)
    if len(material) < MIN_SECRET_BYTES:
        raise ValueError(f"{name} exige pelo menos 32 bytes de material secreto.")
    return material
