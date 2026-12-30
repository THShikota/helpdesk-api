from datetime import UTC, timedelta

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.locks import SLA_PUBLICATION_LOCK, lock_domain
from app.db.session import DatabaseUnavailableError, write_transaction
from app.domain.enums import HistoryEvent, TicketPriority, TicketStatus, UserRole
from app.domain.tickets import (
    ACTIVE_TICKET_STATUSES,
    TicketError,
    TicketFailure,
    eligible_agent,
    require_responsible_or_admin,
    require_support,
)
from app.domain.users import require_admin
from app.models.users import User
from app.repositories import ticket_events, tickets, users
from app.schemas.tickets import ReassignAgent, TicketResponse
from app.services.auth import require_current_user
from app.services.tickets import get_ticket, visible_ticket


def _require_eligible_agent(agent: User | None) -> None:
    if agent is None or not eligible_agent(agent.role, agent.is_active):
        raise TicketError(TicketFailure.AGENT_UNAVAILABLE)


def assign_ticket(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    ticket_id: int,
    requested_agent: int | None,
) -> TicketResponse:
    with write_transaction(session, settings):
        agent_id = claims.user_id if requested_agent is None else requested_agent
        locked = users.lock_users(session, claims.user_id, agent_id)
        actor = require_current_user(locked.get(claims.user_id), claims)
        require_support(actor.role)
        own = actor.role == UserRole.AGENT
        if own != (requested_agent is None):
            raise TicketError(TicketFailure.FORBIDDEN)
        _require_eligible_agent(locked.get(agent_id))
        at = tickets.assign_unassigned(session, ticket_id, agent_id, self_assignment=own)
        if at is None:
            ticket = visible_ticket(session, ticket_id, actor.id, actor.role, lock=True)
            if ticket.status not in ACTIVE_TICKET_STATUSES:
                raise TicketError(TicketFailure.NOT_EDITABLE)
            if ticket.assigned_agent_id is not None:
                raise TicketError(TicketFailure.ALREADY_ASSIGNED)
            if own and ticket.status != TicketStatus.OPEN:
                raise TicketError(TicketFailure.NOT_EDITABLE)
            raise DatabaseUnavailableError("A atribuição não pôde ser confirmada.")
        ticket_events.add_history(
            session,
            ticket_id=ticket_id,
            actor_id=actor.id,
            event=HistoryEvent.TICKET_ASSIGNED,
            at=at,
            previous={"assigned_agent_id": None},
            current={"assigned_agent_id": agent_id},
        )
        session.flush()
        return get_ticket(session, ticket_id, actor.id, actor.role)


def reassign_ticket(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    ticket_id: int,
    data: ReassignAgent,
) -> TicketResponse:
    with write_transaction(session, settings):
        expected = visible_ticket(
            session, ticket_id, claims.user_id, UserRole.ADMIN
        ).assigned_agent_id
        ids = (
            (claims.user_id, data.agent_id)
            if expected is None
            else (claims.user_id, data.agent_id, expected)
        )
        locked = users.lock_users(session, *ids)
        actor = require_current_user(locked.get(claims.user_id), claims)
        require_admin(actor.role)
        ticket = visible_ticket(session, ticket_id, actor.id, actor.role, lock=True)
        previous = ticket.assigned_agent_id
        if ticket.status not in ACTIVE_TICKET_STATUSES or previous is None:
            raise TicketError(TicketFailure.NOT_EDITABLE)
        if data.agent_id == previous:
            raise TicketError(TicketFailure.SAME_ASSIGNEE)
        if previous not in locked:
            # Um novo lock de usuário quebraria a ordem global após obter o lock de chamado.
            raise DatabaseUnavailableError("O responsável mudou durante a reatribuição.")
        _require_eligible_agent(locked.get(data.agent_id))
        at = max(ticket_events.operation_time(session), ticket.updated_at)
        tickets.update_ticket(
            session, ticket_id, {"assigned_agent_id": data.agent_id, "assigned_at": at}, at
        )
        ticket_events.add_history(
            session,
            ticket_id=ticket_id,
            actor_id=actor.id,
            event=HistoryEvent.TICKET_REASSIGNED,
            at=at,
            previous={"assigned_agent_id": previous},
            current={"assigned_agent_id": data.agent_id},
            reason=data.reason,
        )
        session.flush()
        return get_ticket(session, ticket_id, actor.id, actor.role)


def change_priority(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    ticket_id: int,
    priority: TicketPriority,
) -> TicketResponse:
    with write_transaction(session, settings):
        lock_domain(session, SLA_PUBLICATION_LOCK, shared=True)
        actor = require_current_user(users.get_user(session, claims.user_id, lock=True), claims)
        require_support(actor.role)
        ticket = visible_ticket(session, ticket_id, actor.id, actor.role, lock=True)
        require_responsible_or_admin(actor.role, actor.id, ticket.assigned_agent_id)
        if ticket.status not in ACTIVE_TICKET_STATUSES:
            raise TicketError(TicketFailure.NOT_EDITABLE)
        previous = ticket.priority
        if priority != previous:
            sla = ticket_events.lock_sla(session, ticket_id)
            if sla is None:
                raise DatabaseUnavailableError("Controle SLA do chamado indisponível.")
            at = max(ticket_events.operation_time(session), ticket.updated_at, sla.updated_at)
            opening = ticket.created_at.astimezone(UTC)
            ongoing = sla.evaluation_stopped_at is None
            response_pending = ongoing and sla.first_response_at is None
            resolution_pending = ongoing and sla.resolution_met is None
            if response_pending or resolution_pending:
                policy = ticket_events.policy_at(session, priority, opening)
                if policy is None:
                    raise DatabaseUnavailableError("Sem política histórica de SLA aplicável.")
                if response_pending:
                    sla.first_response_due_at = opening + timedelta(
                        minutes=policy.first_response_minutes
                    )
                    sla.response_policy_id = policy.id
                if resolution_pending:
                    sla.resolution_due_at = opening + timedelta(minutes=policy.resolution_minutes)
                    sla.resolution_policy_id = policy.id
                sla.updated_at = at
            tickets.update_ticket(session, ticket_id, {"priority": priority}, at)
            ticket_events.add_history(
                session,
                ticket_id=ticket_id,
                actor_id=actor.id,
                event=HistoryEvent.PRIORITY_CHANGED,
                at=at,
                previous={"priority": previous.value},
                current={"priority": priority.value},
            )
            session.flush()
        return get_ticket(session, ticket_id, actor.id, actor.role)
