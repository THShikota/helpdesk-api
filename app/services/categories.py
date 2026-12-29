from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.session import is_unique_violation, write_transaction
from app.domain.categories import CategoryError, CategoryFailure, can_see_inactive
from app.domain.enums import UserRole
from app.models.tickets import Category
from app.repositories import categories, users
from app.schemas.categories import (
    CategoriesPage,
    CategoryCreate,
    CategoryFields,
    CategoryFilters,
    CategoryPatch,
    CategoryResponse,
)
from app.schemas.pagination import Pagination
from app.services.users import authorize_locked_admin


def ensure_category_exists(session: Session, category_id: int) -> None:
    if not categories.category_exists(session, category_id):
        raise CategoryError(CategoryFailure.NOT_FOUND)


def get_category(session: Session, category_id: int, role: UserRole) -> CategoryResponse:
    record = categories.get_public_category(
        session, category_id, include_inactive=can_see_inactive(role)
    )
    if record is None:
        raise CategoryError(CategoryFailure.NOT_FOUND)
    return CategoryResponse.model_validate(record)


def list_categories(session: Session, filters: CategoryFilters, role: UserRole) -> CategoriesPage:
    total, records = categories.list_public_categories(
        session, filters, include_inactive=can_see_inactive(role)
    )
    return CategoriesPage(
        items=[CategoryResponse.model_validate(record) for record in records],
        pagination=Pagination.from_total(filters, total),
    )


@contextmanager
def _write(session: Session, settings: Settings, claims: AccessTokenClaims) -> Iterator[None]:
    try:
        with write_transaction(session, settings):
            actor = users.lock_users(session, claims.user_id).get(claims.user_id)
            authorize_locked_admin(actor, claims)
            yield
    except IntegrityError as exc:
        if is_unique_violation(exc, table="categories", constraint="uq_categories_normalized_name"):
            raise CategoryError(CategoryFailure.DUPLICATE_NAME) from None
        raise


def _lock_target(session: Session, category_id: int) -> Category:
    category = categories.lock_category(session, category_id)
    if category is None:
        raise CategoryError(CategoryFailure.NOT_FOUND)
    return category


def create_category(
    session: Session, settings: Settings, claims: AccessTokenClaims, data: CategoryCreate
) -> CategoryResponse:
    with _write(session, settings, claims):
        category = categories.add_category(session, name=data.name, description=data.description)
        return CategoryResponse.model_validate(category)


def update_category(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    category_id: int,
    data: CategoryPatch,
) -> CategoryResponse:
    with _write(session, settings, claims):
        category = _lock_target(session, category_id)
        fields: CategoryFields = {}
        if "name" in data.root and data.root["name"] != category.name:
            fields["name"] = data.root["name"]
        if "description" in data.root and data.root["description"] != category.description:
            fields["description"] = data.root["description"]
        if fields:
            category = categories.update_category(session, category_id, fields)
        return CategoryResponse.model_validate(category)


def change_activation(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    category_id: int,
    is_active: bool,
) -> CategoryResponse:
    with _write(session, settings, claims):
        category = _lock_target(session, category_id)
        if category.is_active != is_active:
            category = categories.change_activation(session, category_id, is_active=is_active)
        return CategoryResponse.model_validate(category)
