from enum import StrEnum

from app.domain.enums import UserRole

# Mesmo conjunto Unicode White_Space usado pela validação de nome no PostgreSQL.
_WHITE_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


class CategoryFailure(StrEnum):
    NOT_FOUND = "CATEGORY_NOT_FOUND"
    DUPLICATE_NAME = "CATEGORY_ALREADY_EXISTS"


class CategoryError(ValueError):
    def __init__(self, reason: CategoryFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


def can_see_inactive(role: UserRole) -> bool:
    return role == UserRole.ADMIN


def category_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Texto inválido.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Texto inválido.") from None
    return value


def category_name(value: str) -> str:
    if not value.strip(_WHITE_SPACE):
        raise ValueError("Nome inválido.")
    return category_text(value)
