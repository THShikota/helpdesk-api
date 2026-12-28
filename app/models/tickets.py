from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import (
    Base,
    IdentityMixin,
    TimestampsMixin,
    enum_check,
    nonblank,
    normalized_category,
    reference,
    varchar_enum,
)
from app.domain.enums import TicketPriority, TicketStatus

if TYPE_CHECKING:
    from app.models.interactions import TicketHistory, TicketInteraction
    from app.models.sla import TicketSLA
    from app.models.users import User


class Category(IdentityMixin, TimestampsMixin, Base):
    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint(f"char_length(name) BETWEEN 2 AND 80 AND {nonblank('name')}", name="name"),
        CheckConstraint("updated_at >= created_at", name="timestamp_order"),
        CheckConstraint("is_active = (deactivated_at IS NULL)", name="activation"),
        CheckConstraint("deactivated_at >= created_at", name="deactivation_time"),
    )

    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="category", passive_deletes="all")


Base.metadata.tables[Category.__tablename__].append_constraint(
    Index("uq_categories_normalized_name", normalized_category(Category.name), unique=True)
)


class Ticket(IdentityMixin, TimestampsMixin, Base):
    __tablename__ = "tickets"
    __table_args__ = (
        enum_check("status", TicketStatus),
        enum_check("priority", TicketPriority),
        CheckConstraint(
            f"char_length(title) BETWEEN 5 AND 150 AND {nonblank('title')}", name="title"
        ),
        CheckConstraint(
            f"char_length(description) BETWEEN 10 AND 5000 AND {nonblank('description')}",
            name="description",
        ),
        CheckConstraint(
            "resolution_description IS NULL OR ("
            "char_length(resolution_description) BETWEEN 10 AND 5000 AND "
            f"{nonblank('resolution_description')})",
            name="resolution_description",
        ),
        CheckConstraint(
            "status NOT IN ('IN_PROGRESS', 'WAITING_REQUESTER') OR "
            "(assigned_agent_id IS NOT NULL AND started_at IS NOT NULL)",
            name="active_assignee",
        ),
        CheckConstraint("(assigned_agent_id IS NULL) = (assigned_at IS NULL)", name="assignment"),
        CheckConstraint(
            "(status IN ('RESOLVED', 'CLOSED')) = (resolved_at IS NOT NULL) AND "
            "(resolved_at IS NULL) = (resolution_description IS NULL)",
            name="resolution",
        ),
        CheckConstraint("(status = 'CLOSED') = (closed_at IS NOT NULL)", name="closure"),
        CheckConstraint("(status = 'CANCELED') = (canceled_at IS NOT NULL)", name="cancellation"),
        CheckConstraint(
            "updated_at >= created_at AND "
            "(assigned_at IS NULL OR assigned_at >= created_at) AND "
            "(started_at IS NULL OR started_at >= created_at) AND "
            "(resolved_at IS NULL OR resolved_at >= created_at) AND "
            "(closed_at IS NULL OR closed_at >= resolved_at) AND "
            "(canceled_at IS NULL OR canceled_at >= created_at)",
            name="timestamp_order",
        ),
        Index("ix_tickets_requester_created_id", "requester_id", "created_at", "id"),
        Index("ix_tickets_agent_status", "assigned_agent_id", "status"),
        Index("ix_tickets_status_created_id", "status", "created_at", "id"),
        Index("ix_tickets_category_id", "category_id"),
        Index("ix_tickets_created_id", "created_at", "id"),
    )

    title: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text)
    requester_id: Mapped[int] = mapped_column(BigInteger, reference("users"))
    assigned_agent_id: Mapped[int | None] = mapped_column(BigInteger, reference("users"))
    category_id: Mapped[int] = mapped_column(BigInteger, reference("categories"))
    status: Mapped[TicketStatus] = mapped_column(
        varchar_enum(TicketStatus, 30), server_default=TicketStatus.OPEN.value
    )
    priority: Mapped[TicketPriority] = mapped_column(varchar_enum(TicketPriority, 10))
    resolution_description: Mapped[str | None] = mapped_column(Text)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    requester: Mapped["User"] = relationship(
        back_populates="requested_tickets", foreign_keys=[requester_id]
    )
    assigned_agent: Mapped["User | None"] = relationship(
        back_populates="assigned_tickets", foreign_keys=[assigned_agent_id]
    )
    category: Mapped[Category] = relationship(back_populates="tickets")
    interactions: Mapped[list["TicketInteraction"]] = relationship(
        back_populates="ticket", passive_deletes="all"
    )
    history_entries: Mapped[list["TicketHistory"]] = relationship(
        back_populates="ticket", passive_deletes="all"
    )
    sla: Mapped["TicketSLA | None"] = relationship(back_populates="ticket", passive_deletes="all")
