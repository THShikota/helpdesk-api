from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.core.security.config import JWT_LIFETIME_SECONDS, MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH
from app.core.security.passwords import validate_new_password
from app.domain.enums import UserRole
from app.domain.identity import canonical_email


def _nonblank_credential(value: SecretStr) -> SecretStr:
    if value.get_secret_value().isspace():
        raise ValueError("Informe a credencial.")
    return value


Credential = Annotated[
    SecretStr,
    Field(min_length=1, max_length=MAX_PASSWORD_LENGTH),
    AfterValidator(_nonblank_credential),
]


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    username: str = Field(description="E-mail cadastrado do usuário.")
    password: Credential

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return canonical_email(value)


class PasswordChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    current_password: Credential
    new_password: Annotated[
        SecretStr, Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    ]

    @field_validator("new_password")
    @classmethod
    def verify_policy(cls, value: SecretStr) -> SecretStr:
        password = value.get_secret_value()
        validate_new_password(password)
        try:
            password.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("A senha contém texto Unicode inválido.") from None
        return value


class AccessTokenResponse(BaseModel):
    access_token: str = Field(repr=False)
    token_type: Literal["bearer"] = "bearer"
    expires_in: Literal[1800] = JWT_LIFETIME_SECONDS


class MeResponse(BaseModel):
    id: int
    name: str
    email: str
    role: UserRole
    is_active: bool
