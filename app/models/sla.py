from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import (
    Base,
    CreatedAtMixin,
    IdentityMixin,
    TimestampsMixin,
    enum_check,
    reference,
    varchar_enum,
)
from app.domain.enums import TicketPriority

if TYPE_CHECKING:
    from app.models.tickets import Ticket
    from app.models.users import User


class SLAPolicy(IdentityMixin, CreatedAtMixin, Base):
    __tablename__ = "sla_policies"
    __table_args__ = (
        enum_check("priority", TicketPriority),
        UniqueConstraint("priority", "version", name="uq_sla_policies_priority_version"),
        CheckConstraint("version > 0", name="version"),
        CheckConstraint(
            "first_response_minutes > 0 AND resolution_minutes >= first_response_minutes",
            name="deadlines",
        ),
        Index(
            "uq_sla_policies_active_priority",
            "priority",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    priority: Mapped[TicketPriority] = mapped_column(varchar_enum(TicketPriority, 10))
    version: Mapped[int]
    first_response_minutes: Mapped[int]
    resolution_minutes: Mapped[int]
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    created_by: Mapped[int] = mapped_column(BigInteger, reference("users"))
    creator: Mapped["User"] = relationship(back_populates="created_policies")
    response_slas: Mapped[list["TicketSLA"]] = relationship(
        back_populates="response_policy",
        foreign_keys="TicketSLA.response_policy_id",
        passive_deletes="all",
    )
    resolution_slas: Mapped[list["TicketSLA"]] = relationship(
        back_populates="resolution_policy",
        foreign_keys="TicketSLA.resolution_policy_id",
        passive_deletes="all",
    )


class TicketSLA(TimestampsMixin, Base):
    __tablename__ = "ticket_slas"
    __table_args__ = (
        CheckConstraint(
            "(first_response_at IS NULL AND first_response_met IS NULL) OR "
            "(first_response_at IS NOT NULL AND first_response_met IS NOT NULL AND "
            "first_response_met = (first_response_at <= first_response_due_at))",
            name="response_result",
        ),
        CheckConstraint(
            "updated_at >= created_at AND first_response_due_at >= created_at "
            "AND resolution_due_at >= created_at "
            "AND (first_response_at IS NULL OR first_response_at >= created_at) "
            "AND (evaluation_stopped_at IS NULL OR evaluation_stopped_at >= created_at) "
            "AND (evaluation_stopped_at IS NULL OR first_response_at IS NULL "
            "OR first_response_at <= evaluation_stopped_at)",
            name="timestamp_order",
        ),
        Index(
            "ix_ticket_slas_pending_response",
            "first_response_due_at",
            postgresql_where=text("first_response_at IS NULL AND evaluation_stopped_at IS NULL"),
        ),
        Index(
            "ix_ticket_slas_pending_resolution",
            "resolution_due_at",
            postgresql_where=text("resolution_met IS NULL AND evaluation_stopped_at IS NULL"),
        ),
    )

    ticket_id: Mapped[int] = mapped_column(
        BigInteger, reference("tickets"), primary_key=True, autoincrement=False
    )
    response_policy_id: Mapped[int] = mapped_column(BigInteger, reference("sla_policies"))
    resolution_policy_id: Mapped[int] = mapped_column(BigInteger, reference("sla_policies"))
    first_response_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolution_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_response_met: Mapped[bool | None]
    resolution_met: Mapped[bool | None]
    evaluation_stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ticket: Mapped["Ticket"] = relationship(back_populates="sla")
    response_policy: Mapped[SLAPolicy] = relationship(
        back_populates="response_slas", foreign_keys=[response_policy_id]
    )
    resolution_policy: Mapped[SLAPolicy] = relationship(
        back_populates="resolution_slas", foreign_keys=[resolution_policy_id]
    )
