from datetime import UTC, datetime
from typing import Annotated, Literal, TypedDict

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    RootModel,
    with_config,
)

from app.domain.enums import UserRole
from app.domain.identity import canonical_email
from app.schemas.auth import MeResponse, NewPassword

MAX_USER_ID = 2**63 - 1
MAX_PAGE = 2**31 - 1


def _name(value: str) -> str:
    if value.isspace() or "\x00" in value:
        raise ValueError("Nome inválido.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Nome inválido.") from None
    return value


def positive_decimal(value: object) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        if len(digits) <= 19:
            return int(digits or "0")
    raise ValueError("Informe um inteiro decimal positivo.")


def _query_bool(value: object) -> bool:
    if value == "true" or value is True:
        return True
    if value == "false" or value is False:
        return False
    raise ValueError("Informe true ou false.")


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UserName = Annotated[str, Field(min_length=2, max_length=120), AfterValidator(_name)]
CanonicalEmail = Annotated[
    str,
    Field(description="E-mail de até 254 caracteres na forma canônica."),
    AfterValidator(canonical_email),
]
RoleInput = Annotated[UserRole, Field(strict=False)]
DecimalInput = Annotated[int, BeforeValidator(positive_decimal)]
QueryBool = Annotated[bool, BeforeValidator(_query_bool)]
UTCInstant = Annotated[AwareDatetime, AfterValidator(_as_utc)]
UserSort = Literal["created_at", "id", "name", "email"]


class UserInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class UserCreate(UserInput):
    name: UserName
    email: CanonicalEmail
    password: NewPassword
    role: RoleInput


@with_config(ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True))
class UserProfileFields(TypedDict, total=False):
    name: UserName
    email: CanonicalEmail


class UserProfilePatch(RootModel[Annotated[UserProfileFields, Field(min_length=1)]]):
    pass


class UserRolePatch(UserInput):
    role: RoleInput


class UserActivationPatch(UserInput):
    is_active: bool


class UserFilters(UserInput):
    page: DecimalInput = Field(default=1, ge=1, le=MAX_PAGE)
    page_size: DecimalInput = Field(default=20, ge=1, le=100)
    sort_by: UserSort = "created_at"
    sort_order: Literal["asc", "desc"] = "desc"
    role: RoleInput | None = None
    is_active: QueryBool | None = None


class UserResponse(MeResponse):
    model_config = ConfigDict(from_attributes=True)

    created_at: UTCInstant
    updated_at: UTCInstant


class UserPagination(BaseModel):
    page: int
    page_size: int
    total_items: int
    total_pages: int
    has_next: bool
    has_previous: bool


class UsersPage(BaseModel):
    items: list[UserResponse]
    pagination: UserPagination
