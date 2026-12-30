import logging
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import DateTime, func, select
from sqlalchemy.orm import Session

from app.domain.enums import (
    HistoryEvent,
    HistoryVisibility,
    InteractionOrigin,
    InteractionType,
    TicketPriority,
)
from app.models.interactions import TicketHistory, TicketInteraction
from app.models.sla import SLAPolicy, TicketSLA

_logger = logging.getLogger(__name__)


def operation_time(session: Session) -> datetime:
    instant: datetime = session.execute(
        select(func.clock_timestamp(type_=DateTime(timezone=True)))
    ).scalar_one()
    return instant.astimezone(UTC)


def opening_time(session: Session) -> datetime:
    clock = func.clock_timestamp(type_=DateTime(timezone=True))
    latest = select(func.max(SLAPolicy.created_at)).scalar_subquery()
    row = session.execute(select(clock, latest)).one()
    now = cast(datetime, row[0])
    last_publication = cast(datetime | None, row[1])
    if last_publication is not None and now < last_publication:
        _logger.warning("Relógio do banco anterior à última vigência de política SLA.")
        return last_publication.astimezone(UTC)
    return now.astimezone(UTC)


def policy_at(session: Session, priority: TicketPriority, at: datetime) -> SLAPolicy | None:
    return session.scalar(
        select(SLAPolicy)
        .where(SLAPolicy.priority == priority, SLAPolicy.created_at <= at)
        .order_by(SLAPolicy.created_at.desc(), SLAPolicy.version.desc())
        .limit(1)
    )


def add_initial_sla(session: Session, ticket_id: int, policy: SLAPolicy, at: datetime) -> None:
    session.add(
        TicketSLA(
            ticket_id=ticket_id,
            response_policy_id=policy.id,
            resolution_policy_id=policy.id,
            first_response_due_at=at + timedelta(minutes=policy.first_response_minutes),
            resolution_due_at=at + timedelta(minutes=policy.resolution_minutes),
            created_at=at,
            updated_at=at,
        )
    )


def lock_sla(session: Session, ticket_id: int) -> TicketSLA | None:
    return session.scalar(
        select(TicketSLA)
        .where(TicketSLA.ticket_id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def add_resolution_comment(
    session: Session, ticket_id: int, actor_id: int, content: str, at: datetime
) -> None:
    session.add(
        TicketInteraction(
            ticket_id=ticket_id,
            author_id=actor_id,
            interaction_type=InteractionType.PUBLIC_COMMENT,
            origin=InteractionOrigin.RESOLUTION,
            content=content,
            created_at=at,
        )
    )


def add_history(
    session: Session,
    *,
    ticket_id: int,
    actor_id: int,
    event: HistoryEvent,
    at: datetime,
    previous: dict[str, object] | None,
    current: dict[str, object],
    reason: str | None = None,
    visibility: HistoryVisibility = HistoryVisibility.PUBLIC,
) -> None:
    session.add(
        TicketHistory(
            ticket_id=ticket_id,
            actor_id=actor_id,
            event_type=event,
            visibility=visibility,
            created_at=at,
            previous_values=previous,
            new_values=current,
            reason=reason,
        )
    )
