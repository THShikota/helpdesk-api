from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import (
    ColumnClause,
    RowMapping,
    Select,
    case,
    func,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Session, aliased

from app.domain.enums import TicketPriority, TicketStatus, UserRole
from app.domain.tickets import ACTIVE_TICKET_STATUSES
from app.models.tickets import Category, Ticket
from app.models.users import User
from app.repositories.pagination import fetch_page
from app.schemas.tickets import TicketCreate, TicketFilters

_JSON_ID: ColumnClause[str] = literal_column("'id'")
_JSON_NAME: ColumnClause[str] = literal_column("'name'")


def _public_tickets(actor_id: int, role: UserRole) -> Select[tuple[object, ...]]:
    requester = aliased(User, name="requester")
    assignee = aliased(User, name="assignee")
    query = (
        select(
            Ticket.id,
            Ticket.title,
            Ticket.description,
            Ticket.status,
            Ticket.priority,
            func.json_build_object(_JSON_ID, requester.id, _JSON_NAME, requester.name).label(
                "requester"
            ),
            case(
                (
                    assignee.id.is_not(None),
                    func.json_build_object(_JSON_ID, assignee.id, _JSON_NAME, assignee.name),
                ),
                else_=None,
            ).label("assigned_agent"),
            func.json_build_object(_JSON_ID, Category.id, _JSON_NAME, Category.name).label(
                "category"
            ),
            Ticket.resolution_description,
            Ticket.created_at,
            Ticket.updated_at,
            Ticket.resolved_at,
            Ticket.closed_at,
            Ticket.canceled_at,
        )
        .join(requester, requester.id == Ticket.requester_id)
        .outerjoin(assignee, assignee.id == Ticket.assigned_agent_id)
        .join(Category, Category.id == Ticket.category_id)
    )
    if role == UserRole.REQUESTER:
        query = query.where(Ticket.requester_id == actor_id)
    return query


def get_public_ticket(
    session: Session, ticket_id: int, actor_id: int, role: UserRole
) -> RowMapping | None:
    query = _public_tickets(actor_id, role).where(Ticket.id == ticket_id)
    return session.execute(query).mappings().one_or_none()


def list_public_tickets(
    session: Session, filters: TicketFilters, actor_id: int, role: UserRole
) -> tuple[int, Sequence[RowMapping]]:
    query = _public_tickets(actor_id, role)
    for column, value in (
        (Ticket.status, filters.status),
        (Ticket.priority, filters.priority),
        (Ticket.category_id, filters.category_id),
        (Ticket.requester_id, filters.requester_id),
        (Ticket.assigned_agent_id, filters.assigned_agent_id),
    ):
        if value is not None:
            query = query.where(column == value)
    if filters.unassigned is not None:
        predicate = Ticket.assigned_agent_id.is_(None)
        query = query.where(predicate if filters.unassigned else ~predicate)
    if filters.created_from is not None:
        query = query.where(Ticket.created_at >= filters.created_from)
    if filters.created_to is not None:
        query = query.where(Ticket.created_at < filters.created_to)
    if filters.search is not None:
        query = query.where(
            or_(
                Ticket.title.icontains(filters.search, autoescape=True),
                Ticket.description.icontains(filters.search, autoescape=True),
            )
        )
    if filters.sort_by == "status":
        query = query.add_columns(
            case(
                {value: order for order, value in enumerate(TicketStatus)}, value=Ticket.status
            ).label("status_order")
        )
        return fetch_page(session, query, filters, "status_order")
    if filters.sort_by == "priority":
        priorities = {value: order for order, value in enumerate(TicketPriority)}
        query = query.add_columns(case(priorities, value=Ticket.priority).label("priority_order"))
        return fetch_page(session, query, filters, "priority_order")
    return fetch_page(session, query, filters, filters.sort_by)


def get_edit_target(
    session: Session, ticket_id: int, actor_id: int, role: UserRole, *, lock: bool
) -> Ticket | None:
    query = select(Ticket).where(Ticket.id == ticket_id)
    if role == UserRole.REQUESTER:
        query = query.where(Ticket.requester_id == actor_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return session.scalar(query)


def add_ticket(session: Session, data: TicketCreate, requester_id: int, at: datetime) -> Ticket:
    ticket = Ticket(
        title=data.title,
        description=data.description,
        category_id=data.category_id,
        priority=data.priority,
        status=TicketStatus.OPEN,
        requester_id=requester_id,
        created_at=at,
        updated_at=at,
    )
    session.add(ticket)
    session.flush()
    return ticket


def update_ticket(
    session: Session, ticket_id: int, changes: dict[str, object], at: datetime
) -> None:
    session.execute(update(Ticket).where(Ticket.id == ticket_id).values(**changes, updated_at=at))


def assign_unassigned(
    session: Session, ticket_id: int, agent_id: int, *, self_assignment: bool
) -> datetime | None:
    statuses = (TicketStatus.OPEN,) if self_assignment else ACTIVE_TICKET_STATUSES
    at = func.greatest(func.statement_timestamp(), Ticket.updated_at)
    statement = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.assigned_agent_id.is_(None),
            Ticket.status.in_(statuses),
        )
        .values(assigned_agent_id=agent_id, assigned_at=at, updated_at=at)
        .returning(Ticket.assigned_at)
    )
    return session.execute(statement).scalar_one_or_none()
