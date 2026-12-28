from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Index, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import (
    Base,
    CreatedAtMixin,
    IdentityMixin,
    enum_check,
    nonblank,
    reference,
    varchar_enum,
)
from app.domain.enums import HistoryEvent, HistoryVisibility, InteractionOrigin, InteractionType

if TYPE_CHECKING:
    from app.models.tickets import Ticket
    from app.models.users import User


class TicketInteraction(IdentityMixin, CreatedAtMixin, Base):
    __tablename__ = "ticket_interactions"
    __table_args__ = (
        enum_check("interaction_type", InteractionType),
        enum_check("origin", InteractionOrigin),
        CheckConstraint(
            "((origin = 'MANUAL' AND char_length(content) BETWEEN 1 AND 3000) OR "
            "(origin = 'RESOLUTION' AND interaction_type = 'PUBLIC_COMMENT' AND "
            f"char_length(content) BETWEEN 10 AND 5000)) AND {nonblank('content')}",
            name="content_by_origin",
        ),
        Index("ix_ticket_interactions_ticket_created_id", "ticket_id", "created_at", "id"),
    )

    ticket_id: Mapped[int] = mapped_column(BigInteger, reference("tickets"))
    author_id: Mapped[int] = mapped_column(BigInteger, reference("users"))
    interaction_type: Mapped[InteractionType] = mapped_column(varchar_enum(InteractionType, 20))
    origin: Mapped[InteractionOrigin] = mapped_column(varchar_enum(InteractionOrigin, 10))
    content: Mapped[str] = mapped_column(Text)
    ticket: Mapped["Ticket"] = relationship(back_populates="interactions")
    author: Mapped["User"] = relationship(back_populates="interactions")


class TicketHistory(IdentityMixin, CreatedAtMixin, Base):
    __tablename__ = "ticket_history"
    __table_args__ = (
        enum_check("event_type", HistoryEvent),
        enum_check("visibility", HistoryVisibility),
        CheckConstraint(
            "previous_values IS NULL OR jsonb_typeof(previous_values) = 'object'",
            name="previous_values_object",
        ),
        CheckConstraint(
            "new_values IS NULL OR jsonb_typeof(new_values) = 'object'", name="new_values_object"
        ),
        Index("ix_ticket_history_ticket_created_id", "ticket_id", "created_at", "id"),
    )

    ticket_id: Mapped[int] = mapped_column(BigInteger, reference("tickets"))
    actor_id: Mapped[int] = mapped_column(BigInteger, reference("users"))
    event_type: Mapped[HistoryEvent] = mapped_column(varchar_enum(HistoryEvent, 40))
    visibility: Mapped[HistoryVisibility] = mapped_column(varchar_enum(HistoryVisibility, 10))
    previous_values: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    new_values: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    reason: Mapped[str | None] = mapped_column(Text)
    ticket: Mapped["Ticket"] = relationship(back_populates="history_entries")
    actor: Mapped["User"] = relationship(back_populates="history_events")
