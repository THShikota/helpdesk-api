from enum import StrEnum

from app.domain.enums import UserRole


class CategoryFailure(StrEnum):
    NOT_FOUND = "CATEGORY_NOT_FOUND"
    DUPLICATE_NAME = "CATEGORY_ALREADY_EXISTS"
    INACTIVE = "CATEGORY_INACTIVE"


class CategoryError(ValueError):
    def __init__(self, reason: CategoryFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


def can_see_inactive(role: UserRole) -> bool:
    return role == UserRole.ADMIN
