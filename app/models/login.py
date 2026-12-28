from ipaddress import IPv4Address, IPv6Address

from sqlalchemy import CheckConstraint, Index, String
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, IdentityMixin


class LoginAttempt(IdentityMixin, CreatedAtMixin, Base):
    __tablename__ = "login_attempts"
    __table_args__ = (
        CheckConstraint("account_key COLLATE \"C\" ~ '^[0-9a-f]{64}$'", name="account_key"),
        CheckConstraint(
            "masklen(ip_address) = CASE family(ip_address) WHEN 4 THEN 32 ELSE 128 END",
            name="host_address",
        ),
        Index("ix_login_attempts_account_created", "account_key", "created_at"),
        Index("ix_login_attempts_ip_created", "ip_address", "created_at"),
        Index("ix_login_attempts_created_at", "created_at"),
    )

    account_key: Mapped[str] = mapped_column(String(64))
    ip_address: Mapped[IPv4Address | IPv6Address] = mapped_column(INET)
    succeeded: Mapped[bool]
