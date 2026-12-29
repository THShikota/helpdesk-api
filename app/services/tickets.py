from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.locks import SLA_PUBLICATION_LOCK, lock_domain
from app.db.session import DatabaseUnavailableError, write_transaction
from app.domain.categories import CategoryError, CategoryFailure
from app.domain.enums import HistoryEvent, TicketStatus, UserRole
from app.domain.tickets import (
    ACTIVE_TICKET_STATUSES,
    TicketError,
    TicketFailure,
    can_edit_as_staff,
    require_edit_relation,
)
from app.models.tickets import Category, Ticket
from app.models.users import User
from app.repositories import categories, ticket_events, tickets, users
from app.schemas.pagination import Pagination
from app.schemas.tickets import (
    TicketCreate,
    TicketFilters,
    TicketPatch,
    TicketResponse,
    TicketsPage,
)
from app.services.auth import require_current_user


def get_ticket(session: Session, ticket_id: int, actor_id: int, role: UserRole) -> TicketResponse:
    record = tickets.get_public_ticket(session, ticket_id, actor_id, role)
    if record is None:
        raise TicketError(TicketFailure.NOT_FOUND)
    return TicketResponse.model_validate(record)


def list_tickets(
    session: Session, filters: TicketFilters, actor_id: int, role: UserRole
) -> TicketsPage:
    total, rows = tickets.list_public_tickets(session, filters, actor_id, role)
    return TicketsPage(
        items=[TicketResponse.model_validate(row) for row in rows],
        pagination=Pagination.from_total(filters, total),
    )


def edit_target(
    session: Session, ticket_id: int, actor_id: int, role: UserRole, *, lock: bool = False
) -> Ticket:
    ticket = visible_ticket(session, ticket_id, actor_id, role, lock=lock)
    require_edit_relation(role, actor_id, ticket.requester_id, ticket.assigned_agent_id)
    return ticket


def visible_ticket(
    session: Session, ticket_id: int, actor_id: int, role: UserRole, *, lock: bool = False
) -> Ticket:
    ticket = tickets.get_edit_target(session, ticket_id, actor_id, role, lock=lock)
    if ticket is None:
        raise TicketError(TicketFailure.NOT_FOUND)
    return ticket


def _active_category(category: Category | None) -> None:
    if category is None:
        raise CategoryError(CategoryFailure.NOT_FOUND)
    if not category.is_active:
        raise CategoryError(CategoryFailure.INACTIVE)


def _lock_actor(session: Session, claims: AccessTokenClaims) -> User:
    return require_current_user(users.get_user(session, claims.user_id, lock=True), claims)


def open_ticket(
    session: Session, settings: Settings, claims: AccessTokenClaims, data: TicketCreate
) -> TicketResponse:
    with write_transaction(session, settings):
        lock_domain(session, SLA_PUBLICATION_LOCK, shared=True)
        actor = _lock_actor(session, claims)
        _active_category(categories.lock_category(session, data.category_id))
        at = ticket_events.opening_time(session)
        policy = ticket_events.policy_at(session, data.priority, at)
        if policy is None:
            raise DatabaseUnavailableError("Sem política de SLA aplicável.")
        ticket = tickets.add_ticket(session, data, actor.id, at)
        ticket_events.add_initial_sla(session, ticket.id, policy, at)
        ticket_events.add_history(
            session,
            ticket_id=ticket.id,
            actor_id=actor.id,
            event=HistoryEvent.TICKET_CREATED,
            at=at,
            previous=None,
            current={
                "status": TicketStatus.OPEN.value,
                "priority": data.priority.value,
                "category_id": data.category_id,
            },
        )
        session.flush()
        return get_ticket(session, ticket.id, actor.id, actor.role)


def update_ticket(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    ticket_id: int,
    data: TicketPatch,
) -> TicketResponse:
    with write_transaction(session, settings):
        actor = _lock_actor(session, claims)
        category = (
            categories.lock_category(session, data.root["category_id"])
            if "category_id" in data.root
            else None
        )
        ticket = edit_target(session, ticket_id, actor.id, actor.role, lock=True)
        if ticket.status not in ACTIVE_TICKET_STATUSES or (
            not can_edit_as_staff(actor.role, actor.id, ticket.assigned_agent_id)
            and (ticket.status != TicketStatus.OPEN or ticket.assigned_agent_id is not None)
        ):
            raise TicketError(TicketFailure.NOT_EDITABLE)

        previous: dict[str, object] = {}
        changes: dict[str, object] = {}
        for field, value in data.root.items():
            old = getattr(ticket, field)
            if old != value:
                previous[field] = old
                changes[field] = value

        if "category_id" in changes:
            _active_category(category)
        if changes:
            at = max(ticket_events.operation_time(session), ticket.updated_at)
            tickets.update_ticket(session, ticket_id, changes, at)
            ticket_events.add_history(
                session,
                ticket_id=ticket_id,
                actor_id=actor.id,
                event=HistoryEvent.TICKET_UPDATED,
                at=at,
                previous=previous,
                current=changes,
            )
            session.flush()
        return get_ticket(session, ticket_id, actor.id, actor.role)
