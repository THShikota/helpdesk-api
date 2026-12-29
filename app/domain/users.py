from enum import StrEnum
from typing import TypedDict

from app.domain.enums import UserRole


class UserFailure(StrEnum):
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "USER_NOT_FOUND"
    DUPLICATE_EMAIL = "EMAIL_ALREADY_EXISTS"
    LAST_ACTIVE_ADMIN = "LAST_ACTIVE_ADMIN"
    HAS_ACTIVE_TICKETS = "USER_HAS_ACTIVE_TICKETS"


class UserManagementError(ValueError):
    def __init__(self, reason: UserFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


def require_admin(role: UserRole) -> None:
    if role != UserRole.ADMIN:
        raise UserManagementError(UserFailure.FORBIDDEN)


class UserMutation(TypedDict, total=False):
    name: str
    email: str
    role: UserRole
    is_active: bool
