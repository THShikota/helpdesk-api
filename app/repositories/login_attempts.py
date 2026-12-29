from datetime import datetime, timedelta
from hashlib import sha256
from typing import Final

from sqlalchemy import ColumnElement, DateTime, delete, func, select, text
from sqlalchemy.orm import Session

from app.domain.auth import HostAddress
from app.models.login import LoginAttempt

WINDOW: Final = timedelta(minutes=15)
ACCOUNT_LIMIT: Final = 5
IP_LIMIT: Final = 30
_ACCOUNT_NAMESPACE = 0x48444143
_IP_NAMESPACE = 0x48444950
_ADVISORY_LOCK = text("SELECT pg_advisory_xact_lock(:namespace, :key)")


def _lock_key(material: bytes) -> int:
    return int.from_bytes(sha256(material).digest()[:4], "big", signed=True)


def lock_dimensions(session: Session, account_keys: tuple[str, ...], ip: HostAddress) -> None:
    account_locks = sorted({_lock_key(key.encode("ascii")) for key in account_keys})
    for key in account_locks:
        session.execute(_ADVISORY_LOCK, {"namespace": _ACCOUNT_NAMESPACE, "key": key})
    session.execute(_ADVISORY_LOCK, {"namespace": _IP_NAMESPACE, "key": _lock_key(ip.packed)})


def database_time(session: Session) -> datetime:
    return session.execute(select(func.clock_timestamp(type_=DateTime(timezone=True)))).scalar_one()


def _limiting_failure(
    session: Session, dimension: ColumnElement[bool], limit: int, now: datetime
) -> datetime | None:
    return session.scalar(
        select(LoginAttempt.created_at)
        .where(
            dimension,
            LoginAttempt.succeeded.is_(False),
            LoginAttempt.created_at > now - WINDOW,
            LoginAttempt.created_at <= now,
        )
        .order_by(LoginAttempt.created_at.desc(), LoginAttempt.id.desc())
        .offset(limit - 1)
        .limit(1)
    )


def limiting_failures(
    session: Session, account_keys: tuple[str, ...], ip: HostAddress, now: datetime
) -> tuple[datetime | None, datetime | None]:
    return (
        _limiting_failure(session, LoginAttempt.account_key.in_(account_keys), ACCOUNT_LIMIT, now),
        _limiting_failure(session, LoginAttempt.ip_address == ip, IP_LIMIT, now),
    )


def record_attempt(
    session: Session, account_key: str, ip: HostAddress, at: datetime, *, succeeded: bool
) -> None:
    session.add(
        LoginAttempt(account_key=account_key, ip_address=ip, created_at=at, succeeded=succeeded)
    )
    session.flush()


def delete_batch_before(session: Session, cutoff: datetime, batch_size: int) -> int:
    candidates = (
        select(LoginAttempt.id)
        .where(LoginAttempt.created_at < cutoff)
        .order_by(LoginAttempt.created_at, LoginAttempt.id)
        .limit(batch_size)
        .with_for_update()
    )
    removed = (
        delete(LoginAttempt)
        .where(LoginAttempt.id.in_(candidates))
        .returning(LoginAttempt.id)
        .cte("removed")
    )
    return session.execute(select(func.count()).select_from(removed)).scalar_one()
