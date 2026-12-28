from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.users import User


def find_id_by_email(session: Session, email: str) -> int | None:
    return session.scalar(select(User.id).where(User.email == email))


def get_user(session: Session, user_id: int, *, lock: bool = False) -> User | None:
    query = select(User).where(User.id == user_id).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update()
    return session.scalar(query)


def replace_password(session: Session, user_id: int, password_hash: str) -> None:
    session.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            password_hash=password_hash,
            token_version=User.token_version + 1,
            updated_at=func.greatest(func.clock_timestamp(), User.updated_at),
        )
    )
