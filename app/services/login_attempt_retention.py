from contextlib import suppress
from datetime import UTC, timedelta
from typing import Final

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.session import commit_write, configure_write_timeouts
from app.repositories import login_attempts

RETENTION: Final = timedelta(days=7)
BATCH_SIZE: Final = 500


def prune_attempts(session: Session, settings: Settings) -> int:
    try:
        configure_write_timeouts(session, settings)
        cutoff = login_attempts.database_time(session).astimezone(UTC) - RETENTION
        total = 0
        while True:
            removed = login_attempts.delete_batch_before(session, cutoff, BATCH_SIZE)
            total += removed
            if removed < BATCH_SIZE:
                break
        commit_write(session)
        return total
    except Exception:
        with suppress(SQLAlchemyError):
            session.rollback()
        raise
