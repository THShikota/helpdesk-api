from collections.abc import Sequence

from sqlalchemy import RowMapping, func, select, update
from sqlalchemy.orm import Session

from app.models.tickets import Category
from app.repositories.pagination import fetch_page
from app.schemas.categories import CategoryFields, CategoryFilters

_PUBLIC_COLUMNS = (
    Category.id,
    Category.name,
    Category.description,
    Category.is_active,
    Category.created_at,
    Category.updated_at,
)


def category_exists(session: Session, category_id: int) -> bool:
    return session.scalar(select(Category.id).where(Category.id == category_id)) is not None


def get_public_category(
    session: Session, category_id: int, *, include_inactive: bool
) -> RowMapping | None:
    query = select(*_PUBLIC_COLUMNS).where(Category.id == category_id)
    if not include_inactive:
        query = query.where(Category.is_active.is_(True))
    return session.execute(query).mappings().one_or_none()


def list_public_categories(
    session: Session, filters: CategoryFilters, *, include_inactive: bool
) -> tuple[int, Sequence[RowMapping]]:
    query = select(*_PUBLIC_COLUMNS)
    if not include_inactive:
        query = query.where(Category.is_active.is_(True))
    if filters.is_active is not None:
        query = query.where(Category.is_active.is_(filters.is_active))
    return fetch_page(session, query, filters, filters.sort_by)


def lock_category(session: Session, category_id: int) -> Category | None:
    return session.scalar(
        select(Category)
        .where(Category.id == category_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def add_category(session: Session, *, name: str, description: str | None) -> Category:
    category = Category(name=name, description=description)
    session.add(category)
    session.flush()
    return category


def update_category(session: Session, category_id: int, fields: CategoryFields) -> Category:
    at = func.greatest(func.statement_timestamp(), Category.updated_at)
    query = update(Category).where(Category.id == category_id).values(**fields, updated_at=at)
    return session.execute(
        query.returning(Category).execution_options(populate_existing=True)
    ).scalar_one()


def change_activation(session: Session, category_id: int, *, is_active: bool) -> Category:
    at = func.greatest(func.statement_timestamp(), Category.updated_at)
    query = (
        update(Category)
        .where(Category.id == category_id)
        .values(is_active=is_active, deactivated_at=None if is_active else at, updated_at=at)
    )
    return session.execute(
        query.returning(Category).execution_options(populate_existing=True)
    ).scalar_one()
