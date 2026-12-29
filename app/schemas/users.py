from typing import Annotated, Literal, TypedDict

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    with_config,
)

from app.domain.enums import UserRole
from app.domain.identity import canonical_email
from app.schemas.auth import MeResponse, NewPassword
from app.schemas.common import MAX_BIGINT_ID, QueryBool, StrictInput, UTCInstant
from app.schemas.pagination import PageFilters, Pagination

MAX_USER_ID = MAX_BIGINT_ID


def _name(value: str) -> str:
    if value.isspace() or "\x00" in value:
        raise ValueError("Nome inválido.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Nome inválido.") from None
    return value


UserName = Annotated[str, Field(min_length=2, max_length=120), AfterValidator(_name)]
CanonicalEmail = Annotated[
    str,
    Field(description="E-mail de até 254 caracteres na forma canônica."),
    AfterValidator(canonical_email),
]
RoleInput = Annotated[UserRole, Field(strict=False)]
UserSort = Literal["created_at", "id", "name", "email"]


class UserCreate(StrictInput):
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


class UserRolePatch(StrictInput):
    role: RoleInput


class UserActivationPatch(StrictInput):
    is_active: bool


class UserFilters(PageFilters):
    sort_by: UserSort = "created_at"
    role: RoleInput | None = None
    is_active: QueryBool | None = None


class UserResponse(MeResponse):
    model_config = ConfigDict(from_attributes=True)

    created_at: UTCInstant
    updated_at: UTCInstant


class UserPagination(Pagination):
    pass


class UsersPage(BaseModel):
    items: list[UserResponse]
    pagination: UserPagination
