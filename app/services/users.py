from collections.abc import Iterator
from contextlib import contextmanager, suppress

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import AccessTokenClaims
from app.db.locks import ADMINISTRATION_LOCK, lock_domain
from app.db.session import commit_write, configure_write_timeouts
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.enums import UserRole
from app.domain.users import UserFailure, UserManagementError, UserMutation, require_admin
from app.models.users import User
from app.repositories import users
from app.schemas.users import (
    UserCreate,
    UserFilters,
    UserPagination,
    UserProfilePatch,
    UserResponse,
    UsersPage,
)


def ensure_user_exists(session: Session, user_id: int) -> None:
    if not users.user_exists(session, user_id):
        raise UserManagementError(UserFailure.NOT_FOUND)


def get_user(session: Session, user_id: int) -> UserResponse:
    record = users.get_public_user(session, user_id)
    if record is None:
        raise UserManagementError(UserFailure.NOT_FOUND)
    return UserResponse.model_validate(record)


def list_users(session: Session, filters: UserFilters) -> UsersPage:
    total, records = users.list_public_users(session, filters)
    pages = (total + filters.page_size - 1) // filters.page_size
    return UsersPage(
        items=[UserResponse.model_validate(record) for record in records],
        pagination=UserPagination(
            page=filters.page,
            page_size=filters.page_size,
            total_items=total,
            total_pages=pages,
            has_next=filters.page < pages,
            has_previous=filters.page > 1 and pages > 0,
        ),
    )


@contextmanager
def _write(session: Session, settings: Settings, *, admin_set: bool) -> Iterator[None]:
    try:
        configure_write_timeouts(session, settings)
        if admin_set:
            lock_domain(session, ADMINISTRATION_LOCK)
        yield
        commit_write(session)
    except Exception as exc:
        with suppress(SQLAlchemyError):
            session.rollback()
        if isinstance(exc, IntegrityError):
            diagnostic = getattr(exc.orig, "diag", None)
            if (
                getattr(exc.orig, "sqlstate", None) == "23505"
                and getattr(diagnostic, "table_name", None) == "users"
                and getattr(diagnostic, "constraint_name", None) == "uq_users_email"
            ):
                raise UserManagementError(UserFailure.DUPLICATE_EMAIL) from None
        raise


def _authorize_locked(actor: User | None, claims: AccessTokenClaims) -> None:
    if actor is None or not actor.is_active or actor.token_version != claims.token_version:
        raise AuthenticationError(AuthFailure.REVOKED_TOKEN)
    require_admin(actor.role)


def _target(session: Session, claims: AccessTokenClaims, user_id: int) -> User:
    locked = users.lock_users(session, claims.user_id, user_id)
    _authorize_locked(locked.get(claims.user_id), claims)
    user = locked.get(user_id)
    if user is None:
        raise UserManagementError(UserFailure.NOT_FOUND)
    return user


def _protect_eligibility(session: Session, user: User) -> None:
    if (
        user.role == UserRole.ADMIN
        and user.is_active
        and users.active_admin_id(session, exclude_id=user.id) is None
    ):
        raise UserManagementError(UserFailure.LAST_ACTIVE_ADMIN)
    if user.role == UserRole.AGENT and users.has_active_tickets(session, user.id):
        raise UserManagementError(UserFailure.HAS_ACTIVE_TICKETS)


def create_user(
    session: Session, settings: Settings, claims: AccessTokenClaims, data: UserCreate
) -> UserResponse:
    password_hash = PASSWORD_HASH.hash(data.password.get_secret_value())
    with _write(session, settings, admin_set=data.role == UserRole.ADMIN):
        _authorize_locked(users.lock_users(session, claims.user_id).get(claims.user_id), claims)
        user = users.add_user(
            session, name=data.name, email=data.email, password_hash=password_hash, role=data.role
        )
        return UserResponse.model_validate(user)


def update_profile(
    session: Session,
    settings: Settings,
    claims: AccessTokenClaims,
    user_id: int,
    data: UserProfilePatch,
) -> UserResponse:
    with _write(session, settings, admin_set=False):
        user = _target(session, claims, user_id)
        fields: UserMutation = {}
        if "name" in data.root and data.root["name"] != user.name:
            fields["name"] = data.root["name"]
        if "email" in data.root and data.root["email"] != user.email:
            fields["email"] = data.root["email"]
        if fields:
            user = users.update_user(session, user.id, fields, revoke_token="email" in fields)
        return UserResponse.model_validate(user)


def change_role(
    session: Session, settings: Settings, claims: AccessTokenClaims, user_id: int, role: UserRole
) -> UserResponse:
    with _write(session, settings, admin_set=True):
        user = _target(session, claims, user_id)
        if user.role != role:
            _protect_eligibility(session, user)
            user = users.update_user(session, user.id, {"role": role}, revoke_token=True)
        return UserResponse.model_validate(user)


def change_activation(
    session: Session, settings: Settings, claims: AccessTokenClaims, user_id: int, is_active: bool
) -> UserResponse:
    with _write(session, settings, admin_set=True):
        user = _target(session, claims, user_id)
        if user.is_active != is_active:
            if not is_active:
                _protect_eligibility(session, user)
            user = users.update_user(
                session, user.id, {"is_active": is_active}, revoke_token=not is_active
            )
        return UserResponse.model_validate(user)
