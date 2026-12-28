from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, IdentityMixin, TimestampsMixin, enum_check, nonblank, varchar_enum
from app.domain.enums import UserRole

if TYPE_CHECKING:
    from app.models.interactions import TicketHistory, TicketInteraction
    from app.models.sla import SLAPolicy
    from app.models.tickets import Ticket


class User(IdentityMixin, TimestampsMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email"),
        enum_check("role", UserRole),
        CheckConstraint(f"char_length(name) BETWEEN 2 AND 120 AND {nonblank('name')}", name="name"),
        CheckConstraint(nonblank("email"), name="email_present"),
        CheckConstraint(nonblank("password_hash"), name="password_hash_present"),
        CheckConstraint("token_version > 0", name="token_version"),
        CheckConstraint("updated_at >= created_at", name="timestamp_order"),
        CheckConstraint("is_active = (deactivated_at IS NULL)", name="activation"),
        CheckConstraint("deactivated_at >= created_at", name="deactivation_time"),
    )

    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254, collation="C"))
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[UserRole] = mapped_column(varchar_enum(UserRole, 20))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    token_version: Mapped[int] = mapped_column(server_default=text("1"))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    requested_tickets: Mapped[list["Ticket"]] = relationship(
        back_populates="requester", foreign_keys="Ticket.requester_id", passive_deletes="all"
    )
    assigned_tickets: Mapped[list["Ticket"]] = relationship(
        back_populates="assigned_agent",
        foreign_keys="Ticket.assigned_agent_id",
        passive_deletes="all",
    )
    interactions: Mapped[list["TicketInteraction"]] = relationship(
        back_populates="author", passive_deletes="all"
    )
    history_events: Mapped[list["TicketHistory"]] = relationship(
        back_populates="actor", passive_deletes="all"
    )
    created_policies: Mapped[list["SLAPolicy"]] = relationship(
        back_populates="creator", passive_deletes="all"
    )
