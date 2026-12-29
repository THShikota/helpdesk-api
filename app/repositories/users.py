from collections.abc import Sequence

from sqlalchemy import ColumnElement, RowMapping, asc, desc, func, select, true, update
from sqlalchemy.orm import Session

from app.domain.enums import TicketStatus, UserRole
from app.domain.users import UserMutation
from app.models.tickets import Ticket
from app.models.users import User
from app.schemas.users import UserFilters

_PUBLIC_COLUMNS = (
    User.id,
    User.name,
    User.email,
    User.role,
    User.is_active,
    User.created_at,
    User.updated_at,
)
_SORT_COLUMNS = {
    "id": User.id,
    "name": User.name,
    "email": User.email,
    "created_at": User.created_at,
}
_ACTIVE_STATUSES = (TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING_REQUESTER)


def find_id_by_email(session: Session, email: str) -> int | None:
    return session.scalar(select(User.id).where(User.email == email))


def get_user(session: Session, user_id: int, *, lock: bool = False) -> User | None:
    query = select(User).where(User.id == user_id).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update()
    return session.scalar(query)


def lock_users(session: Session, *ids: int) -> dict[int, User]:
    query = (
        select(User)
        .where(User.id.in_(sorted(set(ids))))
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {user.id: user for user in session.scalars(query)}


def active_admin_id(
    session: Session, *, lock: bool = False, exclude_id: int | None = None
) -> int | None:
    query = select(User.id).where(User.role == UserRole.ADMIN, User.is_active).order_by(User.id)
    if exclude_id is not None:
        query = query.where(User.id != exclude_id)
    if lock:
        query = query.with_for_update()
    return session.scalar(query.limit(1))


def has_active_tickets(session: Session, user_id: int) -> bool:
    active = select(Ticket.id).where(
        Ticket.assigned_agent_id == user_id, Ticket.status.in_(_ACTIVE_STATUSES)
    )
    return session.execute(select(active.exists())).scalar_one()


def user_exists(session: Session, user_id: int) -> bool:
    return session.scalar(select(User.id).where(User.id == user_id)) is not None


def get_public_user(session: Session, user_id: int) -> RowMapping | None:
    query = select(*_PUBLIC_COLUMNS).where(User.id == user_id)
    return session.execute(query).mappings().one_or_none()


def list_public_users(session: Session, filters: UserFilters) -> tuple[int, Sequence[RowMapping]]:
    conditions: list[ColumnElement[bool]] = []
    if filters.role is not None:
        conditions.append(User.role == filters.role)
    if filters.is_active is not None:
        conditions.append(User.is_active.is_(filters.is_active))

    sort_names = (filters.sort_by,) if filters.sort_by == "id" else (filters.sort_by, "id")
    order = asc if filters.sort_order == "asc" else desc
    page = (
        select(*_PUBLIC_COLUMNS)
        .where(*conditions)
        .order_by(*(order(_SORT_COLUMNS[name]) for name in sort_names))
        .offset((filters.page - 1) * filters.page_size)
        .limit(filters.page_size)
        .subquery()
    )
    total = (
        select(func.count().label("total_items")).select_from(User).where(*conditions).subquery()
    )
    # O LEFT JOIN preserva o total quando o recorte da mesma consulta fica vazio.
    query = (
        select(total.c.total_items, *page.c)
        .select_from(total.outerjoin(page, true()))
        .order_by(*(order(page.c[name]) for name in sort_names))
    )
    rows = session.execute(query).mappings().all()
    return rows[0]["total_items"], [row for row in rows if row["id"] is not None]


def add_user(
    session: Session, *, name: str, email: str, password_hash: str, role: UserRole
) -> User:
    user = User(name=name, email=email, password_hash=password_hash, role=role)
    session.add(user)
    session.flush()
    return user


def update_user(
    session: Session, user_id: int, fields: UserMutation, *, revoke_token: bool
) -> User:
    at = func.greatest(func.statement_timestamp(), User.updated_at)
    query = update(User).where(User.id == user_id).values(**fields, updated_at=at)
    if "is_active" in fields:
        query = query.values(deactivated_at=None if fields["is_active"] else at)
    if revoke_token:
        query = query.values(token_version=User.token_version + 1)
    return session.execute(
        query.returning(User).execution_options(populate_existing=True)
    ).scalar_one()


def replace_password(session: Session, user_id: int, password_hash: str) -> None:
    session.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            password_hash=password_hash,
            token_version=User.token_version + 1,
            updated_at=func.greatest(func.clock_timestamp(), User.updated_at),
        )
    )
