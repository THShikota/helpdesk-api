from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.security.accounts import AccountKeys
from app.core.security.passwords import PASSWORD_HASH
from app.db.session import Database
from app.domain.enums import UserRole
from app.main import create_app
from app.models import LoginAttempt, User
from app.repositories import login_attempts
from app.services import login_attempt_retention
from scripts import prune_login_attempts

pytestmark = pytest.mark.postgres_integration

AT = datetime(2026, 12, 29, 12, tzinfo=UTC)
EMAIL = "login-operacional@example.com"
PASSWORD = "Senha-Sintetica-Operacional"
ENDPOINT = "/api/v1/auth/login"
CLIENT_IP = "192.0.2.61"
OTHER_IP = "2001:db8::62"
WINDOW = timedelta(minutes=15)


@pytest.fixture
def database(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    try:
        yield target.database
    finally:
        with target.database.sessions.begin() as session:
            session.execute(delete(LoginAttempt))
            session.execute(delete(User))


@pytest.fixture
def clock(monkeypatch):
    times = [AT]
    monkeypatch.setattr(login_attempts, "database_time", lambda _: times[0])
    return times


def _key(offset: int) -> SecretStr:
    return SecretStr(urlsafe_b64encode(bytes(range(offset, offset + 32))).decode().rstrip("="))


def _settings(
    *, current: int = 32, previous: int | None = None, suspended: bool = False
) -> Settings:
    return Settings(
        environment="test",
        database_url=None,
        jwt_secret=_key(0),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-login-operations",
        account_hmac_key=_key(current),
        account_hmac_previous_key=_key(previous) if previous is not None else None,
        login_suspended=suspended,
    )


def _client(database: Database, settings: Settings, ip: str = CLIENT_IP) -> TestClient:
    app = create_app(settings)
    app.state.database = database
    return TestClient(app, client=(ip, 50000))


def _attempt(at: datetime, *, account: str, ip: str, succeeded: bool = False) -> LoginAttempt:
    return LoginAttempt(
        account_key=account, ip_address=ip_address(ip), succeeded=succeeded, created_at=at
    )


def _count(database: Database, *conditions) -> int:
    query = select(func.count()).select_from(LoginAttempt).where(*conditions)
    with database.sessions() as session:
        return session.execute(query).scalar_one()


def _form(password: str = "incorreta") -> dict[str, str]:
    return {"username": EMAIL, "password": password}


def test_retention_command_preserves_boundary_active_window_and_is_idempotent(
    database, clock, monkeypatch
):
    monkeypatch.setattr(login_attempt_retention, "BATCH_SIZE", 2)
    cutoff = clock[0] - timedelta(days=7)
    account = AccountKeys(_settings()).current(EMAIL)
    preserved = (cutoff, cutoff + timedelta(microseconds=1), clock[0] - timedelta(minutes=1))
    with database.sessions.begin() as session:
        session.add_all(
            _attempt(
                cutoff - timedelta(microseconds=offset),
                account=account,
                ip=CLIENT_IP,
                succeeded=offset == 2,
            )
            for offset in range(1, 4)
        )
        session.add_all(_attempt(at, account=account, ip=CLIENT_IP) for at in preserved)

    assert prune_login_attempts.run() == 3
    assert prune_login_attempts.run() == 0
    with database.sessions() as session:
        records = session.scalars(
            select(LoginAttempt.created_at).order_by(LoginAttempt.created_at)
        ).all()
        assert tuple(records) == preserved


def test_retention_holds_all_batches_in_one_transaction_on_real_failure(
    database, clock, monkeypatch
):
    monkeypatch.setattr(login_attempt_retention, "BATCH_SIZE", 1)
    cutoff = clock[0] - timedelta(days=7)
    real_delete = login_attempts.delete_batch_before
    count = 0
    with database.sessions.begin() as session:
        session.add_all(
            _attempt(cutoff - timedelta(microseconds=i), account="a" * 64, ip=CLIENT_IP)
            for i in (1, 2)
        )

    def fail_second_batch(session, cutoff, batch_size):
        nonlocal count
        count += 1
        if count == 2:
            session.execute(text("SELECT 1 / 0"))
        return real_delete(session, cutoff, batch_size)

    monkeypatch.setattr(login_attempts, "delete_batch_before", fail_second_batch)
    with pytest.raises(DBAPIError):
        prune_login_attempts.run()
    assert count == 2
    assert _count(database, LoginAttempt.created_at < cutoff) == 2


@pytest.mark.parametrize("dimension,limit", [("account", 5), ("ip", 30)])
def test_real_http_login_limit_commits_401_keeps_failures_and_preserves_429(
    database, clock, dimension, limit
):
    settings = _settings()
    keys = AccountKeys(settings)
    account = keys.current(EMAIL)
    previous_at = AT - WINDOW + timedelta(milliseconds=300)
    with database.sessions.begin() as session:
        session.add(
            User(
                name="Pessoa Teste",
                email=EMAIL,
                password_hash=PASSWORD_HASH.hash(PASSWORD),
                role=UserRole.REQUESTER,
            )
        )
        for index in range(limit - 1):
            if dimension == "account":
                record = _attempt(previous_at, account=account, ip=OTHER_IP)
            else:
                record = _attempt(
                    previous_at, account=keys.current(f"previous{index}@example.com"), ip=CLIENT_IP
                )
            session.add(record)

    with _client(database, settings) as client:
        success = client.post(ENDPOINT, data=_form(PASSWORD))
        assert success.status_code == 200
        assert _count(database, LoginAttempt.succeeded.is_(False)) == limit - 1
        rejected = client.post(ENDPOINT, data=_form())
        assert rejected.status_code == 401
        assert rejected.json()["error"]["code"] == "INVALID_CREDENTIALS"
        assert _count(database, LoginAttempt.succeeded.is_(False)) == limit
        assert _count(database, LoginAttempt.succeeded.is_(True)) == 1
        blocked = client.post(ENDPOINT, data=_form())
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "1"
        assert _count(database) == limit + 1
        clock[0] = previous_at + WINDOW
        assert client.post(ENDPOINT, data=_form()).status_code == 401
    assert _count(database) == limit + 2


def test_real_planned_hmac_rotation_preserves_account_and_ip_until_their_boundaries(
    database, clock
):
    previous_settings = _settings()
    transition = _settings(current=64, previous=32)
    replacement = _settings(current=64)
    current, previous = AccountKeys(transition).candidates(EMAIL)
    assert AccountKeys(previous_settings).current(EMAIL) == previous
    assert AccountKeys(replacement).candidates(EMAIL) == (current,)
    with _client(database, previous_settings) as client:
        for _ in range(4):
            assert client.post(ENDPOINT, data=_form()).status_code == 401

    ip_at = AT + timedelta(seconds=2)
    with database.sessions.begin() as session:
        session.add_all(_attempt(ip_at, account="b" * 64, ip=OTHER_IP) for _ in range(30))
    clock[0] = AT + timedelta(seconds=1)
    with _client(database, transition) as client:
        assert client.post(ENDPOINT, data=_form()).status_code == 401
        assert _count(database, LoginAttempt.account_key == previous) == 4
        assert _count(database, LoginAttempt.account_key == current) == 1
        assert client.post(ENDPOINT, data=_form()).status_code == 429
        clock[0] = AT + WINDOW - timedelta(microseconds=1)
        blocked = client.post(ENDPOINT, data=_form())
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "1"

    clock[0] = AT + WINDOW
    with _client(database, replacement) as client:
        assert client.post(ENDPOINT, data=_form()).status_code == 401
    with _client(database, replacement, OTHER_IP) as client:
        blocked = client.post(ENDPOINT, data=_form())
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "2"
    assert _count(database, LoginAttempt.account_key == previous) == 4
    assert _count(database, LoginAttempt.account_key == current) == 2
    assert _count(database) == 36


def test_real_emergency_hmac_suspends_login_and_keeps_older_attempts(database, clock):
    previous_settings = _settings()
    suspended = _settings(current=64, suspended=True)
    replacement = _settings(current=64)
    previous = AccountKeys(previous_settings).current(EMAIL)
    current = AccountKeys(replacement).current(EMAIL)
    with _client(database, previous_settings) as client:
        assert client.post(ENDPOINT, data=_form()).status_code == 401
    clock[0] = AT + WINDOW - timedelta(microseconds=1)
    with _client(database, suspended) as client:
        result = client.post(ENDPOINT, data=_form())
        assert result.status_code == 503 and result.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _count(database) == 1
    clock[0] = AT + WINDOW
    with _client(database, replacement) as client:
        assert client.post(ENDPOINT, data=_form()).status_code == 401
    assert _count(database, LoginAttempt.account_key == previous) == 1
    assert _count(database, LoginAttempt.account_key == current) == 1
