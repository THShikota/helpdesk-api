from contextlib import suppress
from math import ceil

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.accounts import AccountKeys
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import (
    AccessTokenClaims,
    AccessTokens,
    ExpiredTokenError,
    InvalidTokenError,
)
from app.db.session import (
    CommitOutcomeUnknownError,
    configure_write_timeouts,
    is_connection_failure,
)
from app.domain.auth import AuthenticationError, AuthFailure, HostAddress
from app.models.users import User
from app.repositories import login_attempts, users
from app.schemas.auth import AccessTokenResponse, LoginInput, MeResponse, PasswordChangeInput


def validate_token(tokens: AccessTokens, token: str) -> AccessTokenClaims:
    try:
        return tokens.validate(token)
    except InvalidTokenError:
        raise AuthenticationError(AuthFailure.INVALID_TOKEN) from None
    except ExpiredTokenError:
        raise AuthenticationError(AuthFailure.EXPIRED_TOKEN) from None


def _active_user(session: Session, claims: AccessTokenClaims) -> User:
    user = users.get_user(session, claims.user_id)
    if user is None or not user.is_active or user.token_version != claims.token_version:
        raise AuthenticationError(AuthFailure.REVOKED_TOKEN)
    return user


def identify_user(session: Session, claims: AccessTokenClaims) -> MeResponse:
    user = _active_user(session, claims)
    return MeResponse(
        id=user.id, name=user.name, email=user.email, role=user.role, is_active=user.is_active
    )


def _commit(session: Session) -> None:
    try:
        session.commit()
    except DBAPIError as exc:
        if is_connection_failure(exc):
            raise CommitOutcomeUnknownError(
                "Não foi possível confirmar o resultado do commit."
            ) from None
        raise


def login(
    session: Session,
    settings: Settings,
    credentials: LoginInput,
    ip: HostAddress,
    tokens: AccessTokens,
    keys: AccountKeys,
) -> AccessTokenResponse:
    account_keys = keys.candidates(credentials.username)
    try:
        configure_write_timeouts(session, settings)
        login_attempts.lock_dimensions(session, account_keys, ip)
        now = login_attempts.database_time(session)
        limiting = login_attempts.limiting_failures(session, account_keys, ip, now)
        latest = max((attempt for attempt in limiting if attempt is not None), default=None)
        if latest is not None:
            delay = ceil((latest + login_attempts.WINDOW - now).total_seconds())
            raise AuthenticationError(AuthFailure.RATE_LIMITED, retry_after=max(1, delay))

        user_id = users.find_id_by_email(session, credentials.username)
        user = users.get_user(session, user_id, lock=True) if user_id is not None else None
        response = None
        if user is not None and user.is_active and user.email == credentials.username:
            if PASSWORD_HASH.verify(credentials.password.get_secret_value(), user.password_hash):
                response = AccessTokenResponse(
                    access_token=tokens.issue(user.id, user.token_version)
                )
        else:
            PASSWORD_HASH.verify(credentials.password.get_secret_value(), None)

        login_attempts.record_attempt(
            session, account_keys[0], ip, now, succeeded=response is not None
        )
        _commit(session)
    except Exception:
        with suppress(SQLAlchemyError):
            session.rollback()
        raise

    if response is None:
        raise AuthenticationError(AuthFailure.INVALID_CREDENTIALS)
    return response


def change_password(
    session: Session, settings: Settings, claims: AccessTokenClaims, passwords: PasswordChangeInput
) -> None:
    try:
        configure_write_timeouts(session, settings)
        user = users.get_user(session, claims.user_id, lock=True)
        if user is None or not user.is_active:
            raise AuthenticationError(AuthFailure.REVOKED_TOKEN)
        current = passwords.current_password.get_secret_value()
        if not PASSWORD_HASH.verify(current, user.password_hash):
            raise AuthenticationError(AuthFailure.INVALID_CURRENT_PASSWORD)
        if user.token_version != claims.token_version:
            raise AuthenticationError(AuthFailure.REVOKED_TOKEN)
        new = passwords.new_password.get_secret_value()
        if new == current:
            raise AuthenticationError(AuthFailure.UNCHANGED_PASSWORD)
        users.replace_password(session, user.id, PASSWORD_HASH.hash(new))
        _commit(session)
    except Exception:
        with suppress(SQLAlchemyError):
            session.rollback()
        raise
