from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.session import DatabaseUnavailableError, write_transaction
from app.domain.enums import HistoryEvent, HistoryVisibility, TicketStatus, UserRole
from app.domain.ticket_transitions import TransitionFieldsError, is_reopening, require_transition
from app.domain.tickets import TicketError, TicketFailure, eligible_agent
from app.models.sla import TicketSLA
from app.models.tickets import Ticket
from app.models.users import User
from app.repositories import ticket_events, tickets, users
from app.schemas.tickets import TicketResponse, TicketTransition, TransitionFields
from app.services.auth import require_current_user
from app.services.tickets import get_ticket, visible_ticket


def authorize_transition(
    ticket: Ticket, actor_id: int, role: UserRole, target: TicketStatus
) -> None:
    require_transition(
        ticket.status,
        target,
        role=role,
        actor_id=actor_id,
        requester_id=ticket.requester_id,
        assignee_id=ticket.assigned_agent_id,
    )


def _validate_fields(fields: TransitionFields, reopening: bool) -> None:
    target = fields["target_status"]
    if ("resolution_description" in fields) != (target == TicketStatus.RESOLVED):
        raise TransitionFieldsError("Campo de solução incompatível com a transição.")
    if ("reason" in fields) != (target == TicketStatus.CANCELED or reopening):
        raise TransitionFieldsError("Campo de justificativa incompatível com a transição.")
    if not reopening and "agent_id" in fields:
        raise TransitionFieldsError("O campo agent_id é exclusivo da reabertura excepcional.")


def _eligible(user: User | None) -> bool:
    return user is not None and eligible_agent(user.role, user.is_active)


def _replacement(
    actor: User,
    current: User | None,
    candidate: int | None,
    locked: dict[int, User],
    locked_ids: set[int],
    reopening: bool,
) -> int | None:
    if _eligible(current):
        if candidate is not None:
            raise TransitionFieldsError("A reabertura deve manter o responsável elegível.")
        return None
    if not reopening or actor.role != UserRole.ADMIN:
        raise TicketError(TicketFailure.AGENT_UNAVAILABLE)
    if candidate is None:
        raise TransitionFieldsError("Informe um novo analista para reabrir o chamado.")
    if candidate not in locked_ids:
        raise DatabaseUnavailableError("A reabertura passou a exigir outro lock de usuário.")
    if not _eligible(locked.get(candidate)):
        raise TicketError(TicketFailure.AGENT_UNAVAILABLE)
    return candidate


def _resolve(
    session: Session, ticket: Ticket, sla: TicketSLA, actor_id: int, solution: str, at: datetime
) -> None:
    ticket_events.add_resolution_comment(session, ticket.id, actor_id, solution, at)
    if sla.first_response_at is None and actor_id != ticket.requester_id:
        # A matriz já restringiu a resolução a Admin ou ao Agent responsável.
        sla.first_response_at = at
        sla.first_response_met = at <= sla.first_response_due_at
    sla.resolution_met = at <= sla.resolution_due_at
    sla.updated_at = at


def _reopen(ticket: Ticket, sla: TicketSLA, at: datetime) -> dict[str, object]:
    if ticket.resolved_at is None:
        raise DatabaseUnavailableError("Resolução anterior indisponível.")
    snapshot: dict[str, object] = {
        "resolved_at": ticket.resolved_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "resolution_description": ticket.resolution_description,
        "resolution_due_at": sla.resolution_due_at.astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z"),
        "resolution_policy_id": sla.resolution_policy_id,
        "resolution_met": sla.resolution_met,
    }
    sla.resolution_met = None
    sla.updated_at = at
    return snapshot


def _apply(
    session: Session,
    ticket: Ticket,
    sla: TicketSLA,
    actor: User,
    fields: TransitionFields,
    at: datetime,
    replacement: int | None,
) -> None:
    source = ticket.status
    target = fields["target_status"]
    updates: dict[str, object] = {"status": target}
    previous: dict[str, object] = {"status": source.value}
    current: dict[str, object] = {"status": target.value}
    reason = fields.get("reason")
    event = HistoryEvent.STATUS_CHANGED
    if target == TicketStatus.IN_PROGRESS and ticket.started_at is None:
        updates["started_at"] = at

    if target == TicketStatus.RESOLVED:
        event = HistoryEvent.TICKET_RESOLVED
        solution = fields["resolution_description"]
        updates.update(resolution_description=solution, resolved_at=at)
        current.update(
            resolution_description=solution, resolved_at=at.isoformat().replace("+00:00", "Z")
        )
        _resolve(session, ticket, sla, actor.id, solution, at)
    elif is_reopening(source, target):
        event = HistoryEvent.TICKET_REOPENED
        previous.update(_reopen(ticket, sla, at))
        updates.update(resolved_at=None, resolution_description=None)
        if replacement is not None:
            updates.update(assigned_agent_id=replacement, assigned_at=at)
            ticket_events.add_history(
                session,
                ticket_id=ticket.id,
                actor_id=actor.id,
                event=HistoryEvent.TICKET_REASSIGNED,
                at=at,
                previous={"assigned_agent_id": ticket.assigned_agent_id},
                current={"assigned_agent_id": replacement},
                reason=reason,
                visibility=HistoryVisibility.INTERNAL,
            )
            reason = None
    elif target == TicketStatus.CLOSED:
        event = HistoryEvent.TICKET_CLOSED
        updates["closed_at"] = at
    elif target == TicketStatus.CANCELED:
        event = HistoryEvent.TICKET_CANCELED
        updates["canceled_at"] = at
        current.update(
            first_response_pending_overdue=at > sla.first_response_due_at
            if sla.first_response_at is None
            else None,
            resolution_pending_overdue=at > sla.resolution_due_at
            if sla.resolution_met is None
            else None,
        )
        sla.evaluation_stopped_at = at
        sla.updated_at = at

    tickets.update_ticket(session, ticket.id, updates, at)
    ticket_events.add_history(
        session,
        ticket_id=ticket.id,
        actor_id=actor.id,
        event=event,
        at=at,
        previous=previous,
        current=current,
        reason=reason,
    )


def transition_ticket(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    ticket_id: int,
    data: TicketTransition,
) -> TicketResponse:
    fields = data.root
    target = fields["target_status"]
    with write_transaction(session, settings):
        candidate = visible_ticket(session, ticket_id, claims.user_id, UserRole.ADMIN)
        ids = {claims.user_id}
        if candidate.assigned_agent_id is not None:
            ids.add(candidate.assigned_agent_id)
        if is_reopening(candidate.status, target) and "agent_id" in fields:
            ids.add(fields["agent_id"])
        locked = users.lock_users(session, *sorted(ids))
        actor = require_current_user(locked.get(claims.user_id), claims)
        ticket = visible_ticket(session, ticket_id, actor.id, actor.role, lock=True)
        authorize_transition(ticket, actor.id, actor.role, target)
        reopening = is_reopening(ticket.status, target)
        _validate_fields(fields, reopening)
        assignee = ticket.assigned_agent_id
        if assignee is not None and assignee not in ids:
            raise DatabaseUnavailableError("O responsável mudou durante a transição.")

        replacement = (
            _replacement(
                actor,
                locked.get(assignee) if assignee is not None else None,
                fields.get("agent_id"),
                locked,
                ids,
                reopening,
            )
            if target == TicketStatus.IN_PROGRESS
            else None
        )
        sla = ticket_events.lock_sla(session, ticket_id)
        if sla is None:
            raise DatabaseUnavailableError("Controle SLA do chamado indisponível.")
        at = max(
            ticket_events.operation_time(session),
            ticket.updated_at,
            sla.updated_at,
            ticket.resolved_at or ticket.created_at,
        ).astimezone(UTC)
        _apply(session, ticket, sla, actor, fields, at, replacement)
        session.flush()
        return get_ticket(session, ticket_id, actor.id, actor.role)
