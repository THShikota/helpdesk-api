from collections.abc import Iterator

from sqlalchemy.orm import Session
from starlette.requests import Request

from app.db.session import Database


def get_session(request: Request) -> Iterator[Session]:
    database: Database = request.app.state.database
    with database.sessions() as session:
        try:
            yield session
        finally:
            if session.in_transaction():
                session.rollback()
