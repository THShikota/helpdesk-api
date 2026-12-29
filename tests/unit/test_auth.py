from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import StringIO
from ipaddress import ip_address
from json import dumps
from unittest.mock import Mock

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api.dependencies import get_session
from app.api.v1.auth import _tokens
from app.core.config import Settings
from app.core.logging import create_request_logger
from app.core.security.accounts import AccountKeys
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import AccessTokens
from app.domain.auth import HostAddress
from app.domain.enums import UserRole
from app.main import create_app
from app.models.users import User
from app.repositories import login_attempts, users

LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
CHANGE = "/api/v1/auth/change-password"
NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
EMAIL = "person@example.com"
PASSWORD = " SenhaOriginal-fictícia "
NEW = " SenhaNova-de-teste "
IP = ip_address("192.0.2.10")
OTHER_IP = ip_address("2001:db8::12")
SIGNING = bytes(range(32))
CURRENT = bytes(range(32, 64))
PREVIOUS = bytes(range(64, 96))


def key(material: bytes) -> SecretStr:
    return SecretStr(urlsafe_b64encode(material).decode().rstrip("="))


@dataclass
class Attempt:
    account: str
    ip: HostAddress
    at: datetime
    succeeded: bool = False


class SimulatedAuth:
    def __init__(self, settings: Settings, stored: str, logs: StringIO) -> None:
        self.settings = settings
        self.logs = logs
        self.keys = AccountKeys(settings)
        self.now = NOW
        self.session = Mock(spec=Session)
        self.user = User(
            id=7,
            name="Pessoa Teste",
            email=EMAIL,
            role=UserRole.REQUESTER,
            is_active=True,
            token_version=3,
            password_hash=stored,
        )
        self.attempts: list[Attempt] = []
        self.pending: list[Attempt] = []
        self.events: list[str] = []
        self.replacement: str | None = None
        self.session.commit.side_effect = self.commit
        self.session.rollback.side_effect = self.rollback
        self.app = create_app(settings)
        self.app.dependency_overrides[get_session] = self.get_session
        self.app.dependency_overrides[_tokens] = self.token_service

    def get_session(self) -> Session:
        self.events.append("session")
        return self.session

    def token_service(self) -> AccessTokens:
        return AccessTokens(self.settings, clock=lambda: self.now)

    def get_user(self, session: Session, user_id: int, *, lock: bool = False) -> User | None:
        assert session is self.session
        self.events.append("user_lock" if lock else "user_read")
        return self.user if self.user.id == user_id else None

    def find_user(self, session: Session, email: str) -> int | None:
        assert session is self.session
        return self.user.id if self.user.email == email else None

    def limit(self, session: Session, accounts: tuple[str, ...], ip: HostAddress, now: datetime):
        assert session is self.session
        active = [
            attempt
            for attempt in self.attempts
            if not attempt.succeeded and now - timedelta(minutes=15) < attempt.at <= now
        ]
        account_times = sorted((att.at for att in active if att.account in accounts), reverse=True)
        ip_times = sorted((att.at for att in active if att.ip == ip), reverse=True)
        return account_times[4] if len(account_times) >= 5 else None, ip_times[29] if len(
            ip_times
        ) >= 30 else None

    def record(
        self, session: Session, account: str, ip: HostAddress, at: datetime, *, succeeded: bool
    ) -> None:
        assert session is self.session
        self.events.append("flush")
        self.pending.append(Attempt(account, ip, at, succeeded))

    def replace(self, session: Session, user_id: int, password_hash: str) -> None:
        assert session is self.session and user_id == self.user.id
        self.events.append("password_write")
        self.replacement = password_hash

    def commit(self) -> None:
        self.events.append("commit")
        self.attempts.extend(self.pending)
        self.pending.clear()
        if self.replacement is not None:
            self.user.password_hash = self.replacement
            self.user.token_version += 1
            self.replacement = None

    def rollback(self) -> None:
        self.events.append("rollback")
        self.pending.clear()
        self.replacement = None

    def client(self, ip: HostAddress = IP) -> TestClient:
        return TestClient(self.app, client=(str(ip), 50000))

    def bearer(self, user_id: int = 7, version: int = 3) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token_service().issue(user_id, version)}"}


@pytest.fixture(scope="module")
def stored_password() -> str:
    return PASSWORD_HASH.hash(PASSWORD)


@pytest.fixture
def auth_db(monkeypatch: pytest.MonkeyPatch, stored_password: str) -> SimulatedAuth:
    settings = Settings(
        environment="test",
        jwt_secret=key(SIGNING),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-auth-tests",
        account_hmac_key=key(CURRENT),
        account_hmac_previous_key=key(PREVIOUS),
    )
    logs = StringIO()
    logger = create_request_logger(settings)
    logger.handlers[0].setStream(logs)
    monkeypatch.setattr("app.main.create_request_logger", lambda _: logger)
    persistence = SimulatedAuth(settings, stored_password, logs)
    monkeypatch.setattr(users, "get_user", persistence.get_user)
    monkeypatch.setattr(users, "find_id_by_email", persistence.find_user)
    monkeypatch.setattr(users, "replace_password", persistence.replace)
    monkeypatch.setattr(login_attempts, "database_time", lambda _: persistence.now)
    monkeypatch.setattr(login_attempts, "limiting_failures", persistence.limit)
    monkeypatch.setattr(login_attempts, "record_attempt", persistence.record)
    return persistence


def test_login_form_and_me_return_only_contract_fields(auth_db: SimulatedAuth) -> None:
    auth_db.attempts.append(Attempt(auth_db.keys.current(EMAIL), IP, NOW - timedelta(minutes=1)))
    with auth_db.client() as client:
        result = client.post(LOGIN, data={"username": " PERSON@EXAMPLE.COM ", "password": PASSWORD})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert "x-request-id" in result.headers
        body = result.json()
        assert set(body) == {"access_token", "token_type", "expires_in"}
        assert (body["token_type"], body["expires_in"]) == ("bearer", 1800)
        claims = auth_db.token_service().validate(body["access_token"])
        assert (claims.user_id, claims.token_version) == (7, 3)
        assert auth_db.events[-2:] == ["flush", "commit"]
        assert len(auth_db.attempts) == 2
        assert auth_db.attempts[-1] == Attempt(auth_db.keys.current(EMAIL), IP, NOW, True)
        auth_db.user.role = UserRole.AGENT
        me = client.get(ME, headers={"Authorization": f"bEaReR   {body['access_token']}"})
    assert me.status_code == 200
    assert me.headers["cache-control"] == "no-store"
    assert me.json() == {
        "id": 7,
        "name": "Pessoa Teste",
        "email": EMAIL,
        "role": "AGENT",
        "is_active": True,
    }
    assert auth_db.events.count("commit") == 1


@pytest.mark.parametrize("case", ["wrong", "unknown", "inactive", "unusable"])
def test_generic_credentials_failure_is_confirmed_before_401(
    auth_db: SimulatedAuth, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "inactive":
        auth_db.user.is_active = False
    if case == "unusable":
        auth_db.user.password_hash = "hash-inválido"
    candidate = "unknown@example.com" if case == "unknown" else EMAIL
    supplied = "x" if case == "wrong" else PASSWORD
    verifies = Mock(wraps=PASSWORD_HASH.verify)
    monkeypatch.setattr(PASSWORD_HASH, "verify", verifies)
    with auth_db.client() as client:
        response = client.post(LOGIN, data={"username": candidate, "password": supplied})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "INVALID_CREDENTIALS",
            "message": "Credenciais inválidas.",
            "request_id": response.headers["x-request-id"],
        },
    }
    expected_hash = None if case in {"unknown", "inactive"} else auth_db.user.password_hash
    verifies.assert_called_once_with(supplied, expected_hash)
    assert auth_db.events[-2:] == ["flush", "commit"]
    assert auth_db.attempts == [Attempt(auth_db.keys.current(candidate), IP, NOW)]


@pytest.mark.parametrize(
    ("body", "media", "suffix", "status"),
    [
        ("", "", "", 422),
        ("username=person@example.com", "application/x-www-form-urlencoded", "", 422),
        ("username=person@example.com&password=+++", "application/x-www-form-urlencoded", "", 422),
        (
            "username=not-an-email&password=private-credential",
            "application/x-www-form-urlencoded",
            "",
            422,
        ),
        (
            "username=person@example.com&password=" + "p" * 129,
            "application/x-www-form-urlencoded",
            "",
            422,
        ),
        (
            "username=person@example.com&password=p&password=q",
            "application/x-www-form-urlencoded",
            "",
            422,
        ),
        (
            "username=person@example.com&password=p&extra=unneeded",
            "application/x-www-form-urlencoded",
            "",
            422,
        ),
        (
            "username=person@example.com&password=p",
            "application/x-www-form-urlencoded",
            "?extra=1",
            422,
        ),
        ("username=person@example.com&password=%XX", "application/x-www-form-urlencoded", "", 400),
        ("username=person@example.com&password=%FF", "application/x-www-form-urlencoded", "", 400),
        ("username=person@example.com&password", "application/x-www-form-urlencoded", "", 400),
        ("{}", "application/json", "", 415),
        ("username=a&password=b", "multipart/form-data; boundary=example", "", 415),
        ("username=a&password=b", "application/x-www-form-urlencoded; charset=latin-1", "", 415),
        ("p" * 65_537, "application/json", "", 413),
    ],
)
def test_login_input_errors_do_not_reach_the_session(
    auth_db: SimulatedAuth, body: str, media: str, suffix: str, status: int
) -> None:
    with auth_db.client() as client:
        failure = client.post(LOGIN + suffix, content=body, headers={"Content-Type": media})
    assert failure.status_code == status
    assert "private-credential" not in failure.text
    assert failure.headers["cache-control"] == "no-store"
    assert auth_db.events == []


def test_login_fails_closed_without_configuration_or_during_suspension() -> None:
    configurations = (
        Settings(),
        Settings(account_hmac_key=key(CURRENT)),
        Settings(login_suspended=True),
    )
    for settings in configurations:
        with TestClient(create_app(settings), client=(str(IP), 50000)) as client:
            health = client.get("/health/live")
            response = client.post(LOGIN, data={"username": EMAIL, "password": PASSWORD})
        assert health.status_code == 200
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.parametrize(
    ("header", "code"),
    [
        (None, "AUTHENTICATION_REQUIRED"),
        ("Basic private-token", "INVALID_TOKEN"),
        ("Bearer", "INVALID_TOKEN"),
        ("Bearer two tokens", "INVALID_TOKEN"),
        ("Bearer private-token", "INVALID_TOKEN"),
    ],
)
def test_bearer_rejection_has_challenge_and_no_session(
    auth_db: SimulatedAuth, header: str | None, code: str
) -> None:
    with auth_db.client() as client:
        response = client.get(ME, headers={"Authorization": header} if header is not None else {})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == code
    assert response.headers["www-authenticate"] == "Bearer"
    assert "private-token" not in response.text
    assert not auth_db.events


@pytest.mark.parametrize(
    "variant", ["signature", "algorithm", "issuer", "audience", "missing", "type", "expired"]
)
def test_bearer_claims_are_verified_before_database(auth_db: SimulatedAuth, variant: str) -> None:
    instant = int(NOW.timestamp())
    claims = {
        "sub": "7",
        "ver": 3,
        "iss": auth_db.settings.jwt_issuer,
        "aud": auth_db.settings.jwt_audience,
        "iat": instant,
        "exp": instant + 1800,
    }
    material, algorithm = SIGNING, "HS256"
    if variant == "signature":
        material = CURRENT
    elif variant == "algorithm":
        algorithm = "HS512"
        material = SIGNING + CURRENT
    elif variant == "issuer":
        claims["iss"] = "another-issuer"
    elif variant == "audience":
        claims["aud"] = "another-audience"
    elif variant == "missing":
        del claims["ver"]
    elif variant == "type":
        claims["ver"] = True
    else:
        claims.update(iat=instant - 1800, exp=instant)
    token = jwt.encode(claims, material, algorithm=algorithm)
    with auth_db.client() as client:
        response = client.get(ME, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    code = "TOKEN_EXPIRED" if variant == "expired" else "INVALID_TOKEN"
    assert response.json()["error"]["code"] == code
    assert token not in response.text
    assert not auth_db.events


@pytest.mark.parametrize(
    ("user_id", "version", "active"), [(8, 3, True), (7, 2, True), (7, 3, False)]
)
def test_bearer_rejects_missing_inactive_or_revoked_user(
    auth_db: SimulatedAuth, user_id: int, version: int, active: bool
) -> None:
    auth_db.user.is_active = active
    with auth_db.client() as client:
        response = client.get(ME, headers=auth_db.bearer(user_id, version))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TOKEN_REVOKED"
    assert auth_db.events == ["session", "user_read"]


@pytest.mark.parametrize("dimension", ["account", "ip"])
def test_limiting_failure_is_committed_and_next_attempt_blocked(
    auth_db: SimulatedAuth, monkeypatch: pytest.MonkeyPatch, dimension: str
) -> None:
    monkeypatch.setattr(PASSWORD_HASH, "verify", Mock(return_value=False))
    account = auth_db.keys.current(EMAIL)
    threshold = 5 if dimension == "account" else 30
    at = NOW - timedelta(minutes=14, seconds=59, microseconds=100_000)
    for index in range(threshold - 1):
        attempt = (
            Attempt(account, OTHER_IP, at)
            if dimension == "account"
            else Attempt(auth_db.keys.current(f"other{index}@example.com"), IP, at)
        )
        auth_db.attempts.append(attempt)
    with auth_db.client() as client:
        failure = client.post(LOGIN, data={"username": EMAIL, "password": "x"})
        assert failure.status_code == 401
        assert len(auth_db.attempts) == threshold
        blocked = client.post(LOGIN, data={"username": EMAIL, "password": "x"})
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert blocked.headers["retry-after"] == "1"
        assert len(auth_db.attempts) == threshold
        auth_db.now = at + timedelta(minutes=15)
        accepted = client.post(LOGIN, data={"username": EMAIL, "password": "x"})
    assert accepted.status_code == 401
    assert len(auth_db.attempts) == threshold + 1


def test_rotation_uses_both_keys_and_the_later_of_the_two_limits(
    auth_db: SimulatedAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PASSWORD_HASH, "verify", Mock(return_value=False))
    email = "desconhecido@example.com"
    current, previous = auth_db.keys.candidates(email)
    early = NOW - timedelta(minutes=14)
    later = NOW - timedelta(minutes=13, seconds=58, microseconds=900_000)
    auth_db.attempts += [Attempt(previous, OTHER_IP, early) for _ in range(3)]
    auth_db.attempts += [Attempt(current, IP, early), Attempt(previous, IP, early)]
    auth_db.attempts += [Attempt("a" * 64, IP, later) for _ in range(30)]
    with auth_db.client() as client:
        form = {"username": " Desconhecido@Example.COM ", "password": "x"}
        blocked = client.post(LOGIN, data=form)
        assert blocked.status_code == 429
        assert blocked.headers["retry-after"] == "62"
        assert len(auth_db.attempts) == 35
        auth_db.now = later + timedelta(minutes=15)
        failure = client.post(LOGIN, data=form)
    assert failure.status_code == 401
    assert auth_db.attempts[-1] == Attempt(current, IP, auth_db.now)


def test_client_ip_comes_from_asgi_and_is_canonicalized(auth_db: SimulatedAuth) -> None:
    aliases = (OTHER_IP, ip_address("::ffff:192.0.2.10"))
    for source in aliases:
        with auth_db.client(source) as client:
            result = client.post(
                LOGIN,
                data={"username": EMAIL, "password": "x"},
                headers={"X-Forwarded-For": "198.51.100.1", "X-Real-IP": "198.51.100.2"},
            )
        assert result.status_code == 401
    assert [att.ip for att in auth_db.attempts] == [OTHER_IP, IP]


@pytest.mark.parametrize(
    ("peer", "forwarded", "status", "expected_ip"),
    [
        ("192.0.2.90", "2001:db8::42", 401, "2001:db8::42"),
        ("192.0.2.91", "198.51.100.42", 401, "192.0.2.91"),
        ("192.0.2.90", "invalid-address", 503, None),
    ],
)
def test_proxy_forwarding_depends_on_explicit_peer_trust(
    auth_db: SimulatedAuth, peer: str, forwarded: str, status: int, expected_ip: str | None
) -> None:
    wrapped = ProxyHeadersMiddleware(auth_db.app, trusted_hosts=["192.0.2.90"])
    with TestClient(wrapped, client=(peer, 50000)) as client:
        response = client.post(
            LOGIN,
            data={"username": EMAIL, "password": "x"},
            headers={"X-Forwarded-For": forwarded, "X-Real-IP": "198.51.100.11"},
        )
    assert response.status_code == status
    if expected_ip is None:
        assert not auth_db.attempts
    else:
        assert [attempt.ip for attempt in auth_db.attempts] == [ip_address(expected_ip)]


@pytest.mark.parametrize("host", ["invalid-host", "fe80::1%4"])
def test_login_rejects_missing_trustworthy_ip_before_session(
    auth_db: SimulatedAuth, host: str
) -> None:
    with TestClient(auth_db.app, client=(host, 50000)) as client:
        result = client.post(LOGIN, data={"username": EMAIL, "password": "x"})
    assert result.status_code == 503
    assert not auth_db.events


@pytest.mark.parametrize(
    ("operation", "state", "status", "outcome"),
    [
        ("flush", "23514", 500, False),
        ("commit", "40001", 503, False),
        ("commit", "08006", 503, True),
        ("lock", "55P03", 503, False),
        ("lock", "40P01", 503, False),
        ("lock", "57014", 503, False),
    ],
)
def test_database_errors_rollback_and_redact(
    auth_db: SimulatedAuth,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    state: str,
    status: int,
    outcome: bool,
) -> None:
    driver = Exception("private-db-marker")
    driver.sqlstate = state
    error_type = IntegrityError if operation == "flush" else OperationalError
    failure = error_type("private SQL", {"password": PASSWORD}, driver)
    if operation == "flush":
        monkeypatch.setattr(login_attempts, "record_attempt", Mock(side_effect=failure))
    elif operation == "commit":
        auth_db.session.commit.side_effect = failure
    else:
        monkeypatch.setattr(login_attempts, "lock_dimensions", Mock(side_effect=failure))
    submitted_password = PASSWORD if outcome else "short-invalid"
    with auth_db.client() as client:
        result = client.post(LOGIN, data={"username": EMAIL, "password": submitted_password})
    assert result.status_code == status
    assert result.json()["error"]["code"] == (
        "SERVICE_UNAVAILABLE" if status == 503 else "INTERNAL_SERVER_ERROR"
    )
    assert auth_db.events[-1] == "rollback"
    assert not auth_db.attempts and not auth_db.pending
    logs = auth_db.logs.getvalue()
    assert ('"commit_outcome": "unknown"' in logs) == outcome
    for sensitive in ("private-db-marker", "private SQL", submitted_password, EMAIL):
        assert sensitive not in logs and sensitive not in result.text


def test_changes_own_password_and_revokes_the_token_atomically(auth_db: SimulatedAuth) -> None:
    bearer = auth_db.bearer()
    with auth_db.client() as client:
        result = client.post(
            CHANGE, headers=bearer, json={"current_password": PASSWORD, "new_password": NEW}
        )
        assert result.status_code == 204
        assert not result.content
        assert result.headers["cache-control"] == "no-store"
        assert auth_db.events == ["session", "user_read", "user_lock", "password_write", "commit"]
        revoked = client.get(ME, headers=bearer)
        assert revoked.json()["error"]["code"] == "TOKEN_REVOKED"
        again = client.post(LOGIN, data={"username": EMAIL, "password": NEW})
    assert again.status_code == 200
    assert auth_db.token_service().validate(again.json()["access_token"]).token_version == 4
    assert PASSWORD_HASH.verify(NEW, auth_db.user.password_hash)


@pytest.mark.parametrize(
    ("current", "new", "expected_field"),
    [
        ("wrong", NEW, "current_password"),
        (PASSWORD, PASSWORD, "new_password"),
        (PASSWORD, "too short", "body"),
        (PASSWORD, " " * 15, "body"),
        (PASSWORD, "senha com unicode inválido \ud800", "body"),
    ],
)
def test_password_change_validation_is_redacted(
    auth_db: SimulatedAuth, current: str, new: str, expected_field: str
) -> None:
    with auth_db.client() as client:
        headers = {**auth_db.bearer(), "Content-Type": "application/json"}
        result = client.post(
            CHANGE,
            headers=headers,
            content=dumps({"current_password": current, "new_password": new}),
        )
    assert result.status_code == 422
    error = result.json()["error"]
    assert error["details"][0]["field"] == expected_field
    assert current not in result.text and new not in result.text
    assert "commit" not in auth_db.events and auth_db.user.token_version == 3


@pytest.mark.parametrize(
    ("update", "status"), [("active", 401), ("removed", 401), ("version", 401), ("hash", 422)]
)
def test_password_change_revalidates_concurrent_mutations_under_lock(
    auth_db: SimulatedAuth, monkeypatch: pytest.MonkeyPatch, update: str, status: int
) -> None:
    def changing_user(session: Session, user_id: int, *, lock: bool = False) -> User | None:
        if lock:
            if update == "removed":
                return None
            if update == "active":
                auth_db.user.is_active = False
            if update == "version":
                auth_db.user.token_version += 1
            if update == "hash":
                auth_db.user.password_hash = PASSWORD_HASH.hash(NEW)
                auth_db.user.token_version += 1
        return auth_db.get_user(session, user_id, lock=lock)

    monkeypatch.setattr(users, "get_user", changing_user)
    with auth_db.client() as client:
        result = client.post(
            CHANGE,
            headers=auth_db.bearer(),
            json={"current_password": PASSWORD, "new_password": NEW},
        )
    assert result.status_code == status
    assert auth_db.events[-1] == "rollback"
    assert "password_write" not in auth_db.events and "commit" not in auth_db.events


def test_private_http_parser_order_and_openapi(auth_db: SimulatedAuth) -> None:
    header = {"Content-Type": "application/json"}
    duplicates = (
        '{"current_password":"private-old","new_password":"private-new","new_password":"extra"}'
    )
    with auth_db.client() as client:
        assert client.post(CHANGE, headers=header, content="{").status_code == 400
        assert client.post(CHANGE, headers=header, content=duplicates).status_code == 401
        assert (
            client.post(
                CHANGE, headers={**header, **auth_db.bearer()}, content=duplicates
            ).status_code
            == 422
        )
        assert client.get(ME + "?extra=1", headers=auth_db.bearer()).status_code == 422
        assert (
            client.request("GET", ME, headers=auth_db.bearer(), json={"body": True}).status_code
            == 422
        )
        assert (
            client.get(
                ME, headers=[("Authorization", "Bearer x"), ("Authorization", "Bearer y")]
            ).status_code
            == 401
        )
        paths = client.get("/openapi.json").json()["paths"]
    login = paths[LOGIN]["post"]
    content = login["requestBody"]["content"]
    assert set(content) == {"application/x-www-form-urlencoded"}
    assert set(content["application/x-www-form-urlencoded"]["schema"]["required"]) == {
        "username",
        "password",
    }
    assert "Retry-After" in login["responses"]["429"]["headers"]
    assert paths[ME]["get"]["security"] == [{"HTTPBearer": []}]
    change = paths[CHANGE]["post"]
    assert change["security"] == [{"HTTPBearer": []}]
    assert "content" not in change["responses"]["204"]
