from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
from threading import Barrier, Event
from typing import Literal

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.accounts import AccountKeys
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import AccessTokenClaims, AccessTokens
from app.db.session import Database
from app.domain.auth import AuthenticationError, AuthFailure, HostAddress
from app.domain.enums import UserRole
from app.models import LoginAttempt, User
from app.repositories import login_attempts, users
from app.schemas.auth import AccessTokenResponse, LoginInput, PasswordChangeInput
from app.services import auth

pytestmark = pytest.mark.postgres_integration
PASSWORD = "Senha-Original-de-teste"
REPLACEMENT = "Senha-Atualizada-de-teste"


def _key(offset: int) -> SecretStr:
    return SecretStr(urlsafe_b64encode(bytes(range(offset, offset + 32))).decode().rstrip("="))


@pytest.fixture
def auth_settings() -> Settings:
    return Settings(
        environment="test",
        jwt_secret=_key(0),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-postgres-integration",
        account_hmac_key=_key(32),
        account_hmac_previous_key=_key(64),
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )


def _login(
    database: Database, settings: Settings, email: str, ip: HostAddress, password: str = "x"
) -> AuthFailure | AccessTokenResponse:
    with database.sessions() as session:
        try:
            return auth.login(
                session,
                settings,
                LoginInput(username=email, password=SecretStr(password)),
                ip,
                AccessTokens(settings),
                AccountKeys(settings),
            )
        except AuthenticationError as exc:
            return exc.reason


def _add_user(database: Database, email: str) -> int:
    with database.sessions() as session:
        user = User(
            email=email,
            password_hash=PASSWORD_HASH.hash(PASSWORD),
            name="Pessoa Teste",
            role=UserRole.REQUESTER,
        )
        session.add(user)
        session.flush()
        user_id = user.id
        session.commit()
        return user_id


def _count(session: Session, *criteria) -> int:
    return session.execute(
        select(func.count()).select_from(LoginAttempt).where(*criteria)
    ).scalar_one()


def test_invalid_attempt_is_committed_and_database_error_rolls_back(
    isolated_database, auth_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = isolated_database[0].database
    email = "commit-integration@example.com"
    ip = ip_address("2001:db8::b1")
    key = AccountKeys(auth_settings).current(email)
    assert _login(database, auth_settings, email, ip) is AuthFailure.INVALID_CREDENTIALS
    with database.sessions() as session:
        attempt = session.execute(
            select(LoginAttempt).where(LoginAttempt.account_key == key)
        ).scalar_one()
        assert attempt.ip_address == ip and not attempt.succeeded

    record = login_attempts.record_attempt

    def fail_after_flush(session: Session, *args, **kwargs) -> None:
        record(session, *args, **kwargs)
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(login_attempts, "record_attempt", fail_after_flush)
    with pytest.raises(DBAPIError):
        _login(database, auth_settings, email, ip)
    with database.sessions() as session:
        assert _count(session, LoginAttempt.account_key == key) == 1


def test_concurrent_attempts_by_account_do_not_exceed_limit(
    isolated_database, auth_settings: Settings
) -> None:
    database = isolated_database[0].database
    email = "parallel-account@example.com"
    addresses = [ip_address(f"192.0.2.{i}") for i in range(31, 37)]
    start = Barrier(len(addresses), timeout=15)

    def attempt(ip: HostAddress) -> AuthFailure | AccessTokenResponse:
        start.wait()
        return _login(database, auth_settings, email, ip)

    with ThreadPoolExecutor(max_workers=len(addresses)) as pool:
        results = list(pool.map(attempt, addresses))
    assert results.count(AuthFailure.INVALID_CREDENTIALS) == 5
    assert results.count(AuthFailure.RATE_LIMITED) == 1
    key = AccountKeys(auth_settings).current(email)
    with database.sessions() as session:
        assert (
            _count(session, LoginAttempt.account_key == key, LoginAttempt.succeeded.is_(False)) == 5
        )


@pytest.mark.parametrize("limit", ["ip", "rotation"])
def test_concurrent_attempts_respect_ip_and_rotated_account_locks(
    isolated_database, auth_settings: Settings, limit: str
) -> None:
    database = isolated_database[0].database
    keys = AccountKeys(auth_settings)
    ip = ip_address("2001:db8::b2" if limit == "ip" else "2001:db8::b3")
    second_ip = ip_address("2001:db8::b4")
    email = "integration-rotation@example.com"
    current, previous = keys.candidates(email)
    with database.sessions() as session:
        now = login_attempts.database_time(session)
        if limit == "ip":
            entries = [keys.current(f"quota-{i}@example.com") for i in range(29)]
            contenders = [("ip-one@example.com", ip), ("ip-two@example.com", ip)]
            expected = 30
        else:
            entries = [previous, previous, previous, current]
            contenders = [(email, ip), (email, second_ip)]
            expected = 5
        session.add_all(
            LoginAttempt(account_key=key, ip_address=ip, succeeded=False, created_at=now)
            for key in entries
        )
        session.commit()
    start = Barrier(2, timeout=15)

    def attempt(contender: tuple[str, HostAddress]) -> AuthFailure | AccessTokenResponse:
        start.wait()
        return _login(database, auth_settings, *contender)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, contenders))
    assert results.count(AuthFailure.INVALID_CREDENTIALS) == 1
    assert results.count(AuthFailure.RATE_LIMITED) == 1
    with database.sessions() as session:
        if limit == "ip":
            assert _count(session, LoginAttempt.ip_address == ip) == expected
        else:
            assert _count(session, LoginAttempt.account_key.in_((current, previous))) == expected
            assert _count(session, LoginAttempt.account_key == previous) == 3
            assert _count(session, LoginAttempt.account_key == current) == 2


@pytest.mark.parametrize("mutation", ["password", "deactivate"])
def test_login_reloads_user_after_concurrent_change(
    isolated_database,
    auth_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    mutation: Literal["password", "deactivate"],
) -> None:
    database = isolated_database[0].database
    email = f"concurrent-{mutation}@example.com"
    user_id = _add_user(database, email)
    ip = ip_address("2001:db8::b5" if mutation == "password" else "2001:db8::b6")
    real_get_user = users.get_user
    about_to_lock = Event()

    def observe_lock(session: Session, candidate: int, *, lock: bool = False) -> User | None:
        if lock:
            about_to_lock.set()
        return real_get_user(session, candidate, lock=lock)

    monkeypatch.setattr(users, "get_user", observe_lock)
    with ThreadPoolExecutor(max_workers=1) as pool, database.sessions() as writer:
        user = real_get_user(writer, user_id, lock=True)
        assert user is not None
        if mutation == "password":
            users.replace_password(writer, user_id, PASSWORD_HASH.hash(REPLACEMENT))
        else:
            user.is_active = False
            user.deactivated_at = login_attempts.database_time(writer)
            user.token_version += 1
            writer.flush()
        future = pool.submit(_login, database, auth_settings, email, ip, PASSWORD)
        assert about_to_lock.wait(timeout=15)
        writer.commit()
        assert future.result(timeout=15) is AuthFailure.INVALID_CREDENTIALS
    key = AccountKeys(auth_settings).current(email)
    with database.sessions() as session:
        assert (
            _count(session, LoginAttempt.account_key == key, LoginAttempt.succeeded.is_(False)) == 1
        )


def test_concurrent_password_changes_have_one_winner(
    isolated_database, auth_settings: Settings
) -> None:
    database = isolated_database[0].database
    user_id = _add_user(database, "concurrent-change@example.com")
    claims: AccessTokenClaims = AccessTokens(auth_settings).validate(
        AccessTokens(auth_settings).issue(user_id, 1)
    )
    start = Barrier(2, timeout=15)

    def change(_: int) -> AuthFailure | None:
        with database.sessions() as session:
            auth.identify_user(session, claims)
            start.wait()
            try:
                auth.change_password(
                    session,
                    auth_settings,
                    claims,
                    PasswordChangeInput(
                        current_password=SecretStr(PASSWORD), new_password=SecretStr(REPLACEMENT)
                    ),
                )
            except AuthenticationError as exc:
                return exc.reason
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(change, range(2)))
    assert results.count(None) == 1
    assert results.count(AuthFailure.INVALID_CURRENT_PASSWORD) == 1
    with database.sessions() as session:
        user = users.get_user(session, user_id)
        assert user is not None and user.token_version == 2
        assert PASSWORD_HASH.verify(REPLACEMENT, user.password_hash)
        with pytest.raises(AuthenticationError, match="TOKEN_REVOKED"):
            auth.identify_user(session, claims)
