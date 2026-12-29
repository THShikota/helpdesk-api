from base64 import urlsafe_b64encode
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from json import dumps
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.api.dependencies import get_session
from app.api.v1.auth import _tokens
from app.core.config import Settings
from app.core.logging import create_request_logger
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import AccessTokens
from app.domain.enums import UserRole
from app.main import create_app
from app.models.users import User
from app.repositories import login_attempts, users
from app.schemas.users import MAX_USER_ID, UserFilters

BASE = "/api/v1/users"
AUTH = "/api/v1/auth"
NOW = datetime(2026, 12, 28, 12, 0, 0, 123456, tzinfo=UTC)
ZONE = timezone(-timedelta(hours=3))
PASSWORD = " Credencial-Apenas-Em-Teste "
NEXT_PASSWORD = " Nova-credencial-para-teste "
FIELDS = {"id", "name", "email", "role", "is_active", "created_at", "updated_at"}
REGISTER = {
    "name": "Pessoa Sintética",
    "email": " NOVA@EXAMPLE.COM ",
    "role": "AGENT",
    "password": PASSWORD,
}
ENDPOINTS = [
    ("POST", "", REGISTER),
    ("GET", "", None),
    ("GET", "/2", None),
    ("PATCH", "/2", {"name": "Novo nome"}),
    ("PATCH", "/2/role", {"role": "ADMIN"}),
    ("PATCH", "/2/activation", {"is_active": False}),
]


def secret(start: int) -> SecretStr:
    return SecretStr(urlsafe_b64encode(bytes(range(start, start + 32))).decode().rstrip("="))


def public(row: User) -> dict:
    return {key: getattr(row, key) for key in FIELDS}


class DriverError(Exception):
    def __init__(self, state: str, constraint: str = "", table: str = "users") -> None:
        super().__init__("private-driver-message")
        self.sqlstate = state
        self.diag = SimpleNamespace(constraint_name=constraint, table_name=table)


class UserHarness:
    def __init__(self, settings: Settings, stored: str, logs: StringIO) -> None:
        self.settings = settings
        self.stored = stored
        self.logs = logs
        self.events = []
        self.rows = {}
        self.pending = {}
        self.with_tickets = set()
        self.before_lock: Callable[[], None] | None = None
        self.session = Mock(spec=Session)
        self.session.commit.side_effect = self.commit
        self.session.rollback.side_effect = self.rollback
        self.session.execute.side_effect = self.execute
        self.new_user(1, UserRole.ADMIN)
        self.new_user(2, UserRole.AGENT)
        self.new_user(3, UserRole.REQUESTER)
        self.app = create_app(settings)
        self.app.dependency_overrides[get_session] = self.session_dependency
        self.app.dependency_overrides[_tokens] = lambda: self.tokens()

    def session_dependency(self):
        self.events.append("session")
        return self.session

    def tokens(self, now=NOW):
        return AccessTokens(self.settings, clock=lambda: now)

    def bearer(self, id=1, *, version=None, now=NOW):
        ver = self.rows[id].token_version if version is None else version
        return {"Authorization": "Bearer " + self.tokens(now).issue(id, ver)}

    def client(self):
        return TestClient(self.app, client=("192.0.2.75", 56000))

    def new_user(self, id, role):
        row = User(
            id=id,
            name=f"Pessoa {id}",
            email=f"pessoa{id}@example.com",
            password_hash=self.stored,
            role=role,
            is_active=True,
            token_version=1,
            created_at=NOW.astimezone(ZONE),
            updated_at=NOW.astimezone(ZONE),
            deactivated_at=None,
        )
        self.rows[id] = row
        return row

    def execute(self, command, parameters=None):
        if "pg_advisory_xact_lock" in str(command):
            self.events.append(("advisory", parameters))
        else:
            self.events.append("timeouts")
        return Mock()

    def get_user(self, session, id, *, lock=False):
        assert session is self.session
        self.events.append(("auth_row", id, lock))
        return self.rows.get(id)

    def lock_users(self, session, *ids):
        assert session is self.session
        self.events.append(("lock_users", tuple(ids)))
        if self.before_lock is not None:
            self.before_lock()
        return {id: self.rows[id] for id in ids if id in self.rows}

    def other_admin(self, session, *, exclude_id=None, lock=False):
        self.events.append(("other_admin", exclude_id))
        return next(
            (
                row.id
                for row in self.rows.values()
                if row.role == UserRole.ADMIN and row.is_active and row.id != exclude_id
            ),
            None,
        )

    def active_tickets(self, session, user_id):
        self.events.append(("active_tickets", user_id))
        return user_id in self.with_tickets

    def find_email(self, session, email):
        return next((row.id for row in self.rows.values() if row.email == email), None)

    def get_public(self, session, id):
        self.events.append(("detail", id))
        row = self.rows.get(id)
        return public(row) if row is not None else None

    def list_public(self, session, filters: UserFilters):
        self.events.append(("list", filters))
        matching = [
            row
            for row in self.rows.values()
            if (filters.role is None or filters.role == row.role)
            and (filters.is_active is None or filters.is_active == row.is_active)
        ]
        matching.sort(
            key=lambda r: (getattr(r, filters.sort_by), r.id), reverse=filters.sort_order == "desc"
        )
        offset = (filters.page - 1) * filters.page_size
        return len(matching), list(map(public, matching[offset : offset + filters.page_size]))

    def ensure_unique(self, email, *, exclude=None):
        dupe = next((r for r in self.rows.values() if r.email == email and r.id != exclude), None)
        if dupe is not None:
            raise IntegrityError(
                "private SQL", {"email": email}, DriverError("23505", "uq_users_email")
            )

    def add_user(self, session, *, name, email, password_hash, role):
        self.events.append("insert")
        self.ensure_unique(email)
        id = max(self.rows) + 1
        self.pending[id] = User(
            id=id,
            name=name,
            email=email,
            password_hash=password_hash,
            role=role,
            is_active=True,
            token_version=1,
            created_at=NOW,
            updated_at=NOW,
            deactivated_at=None,
        )
        return self.pending[id]

    def update_user(self, session, id, fields, *, revoke_token):
        self.events.append(("update", id, fields, revoke_token))
        old = self.rows[id]
        if "email" in fields:
            self.ensure_unique(fields["email"], exclude=id)
        at = max(NOW, old.updated_at) + timedelta(microseconds=1)
        new = User(
            **{
                **public(old),
                "password_hash": old.password_hash,
                "deactivated_at": old.deactivated_at,
                "token_version": old.token_version + int(revoke_token),
                "updated_at": at,
                **fields,
            }
        )
        if "is_active" in fields:
            new.deactivated_at = None if new.is_active else at
        self.pending[id] = new
        return new

    def replace_password(self, session, id, password_hash):
        self.update_user(session, id, {"password_hash": password_hash}, revoke_token=True)

    def commit(self):
        self.events.append("commit")
        self.rows.update(self.pending)
        self.pending.clear()

    def rollback(self):
        self.events.append("rollback")
        self.pending.clear()


@pytest.fixture(scope="module")
def password_hash():
    return PASSWORD_HASH.hash(PASSWORD)


@pytest.fixture
def harness(monkeypatch, password_hash):
    settings = Settings(
        environment="test",
        jwt_secret=secret(0),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-users-tests",
        account_hmac_key=secret(32),
    )
    stream = StringIO()
    logger = create_request_logger(settings)
    logger.handlers[0].setStream(stream)
    monkeypatch.setattr("app.main.create_request_logger", lambda _: logger)
    h = UserHarness(settings, password_hash, stream)
    for name, stub in {
        "get_user": h.get_user,
        "lock_users": h.lock_users,
        "get_public_user": h.get_public,
        "list_public_users": h.list_public,
        "user_exists": lambda _session, id: id in h.rows,
        "active_admin_id": h.other_admin,
        "has_active_tickets": h.active_tickets,
        "find_id_by_email": h.find_email,
        "add_user": h.add_user,
        "update_user": h.update_user,
        "replace_password": h.replace_password,
    }.items():
        monkeypatch.setattr(users, name, stub)
    monkeypatch.setattr(login_attempts, "database_time", lambda _: NOW)
    monkeypatch.setattr(login_attempts, "limiting_failures", lambda *_: (None, None))
    monkeypatch.setattr(login_attempts, "record_attempt", Mock())
    return h


@pytest.mark.parametrize("method,path,body", ENDPOINTS)
@pytest.mark.parametrize("actor", [2, 3])
def test_agent_and_requester_are_blocked_before_resource_access(harness, method, path, body, actor):
    with harness.client() as client:
        response = client.request(method, BASE + path, headers=harness.bearer(actor), json=body)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.headers["cache-control"] == "no-store"
    assert harness.events == ["session", ("auth_row", actor, False)]


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("missing", "AUTHENTICATION_REQUIRED"),
        ("invalid", "INVALID_TOKEN"),
        ("expired", "TOKEN_EXPIRED"),
        ("revoked", "TOKEN_REVOKED"),
        ("inactive", "TOKEN_REVOKED"),
    ],
)
def test_administrative_authentication_errors(harness, scenario, expected):
    token = harness.bearer()
    if scenario == "missing":
        token = {}
    if scenario == "invalid":
        token = {"Authorization": "Bearer private-token"}
    if scenario == "expired":
        token = harness.bearer(now=NOW - timedelta(minutes=30))
    if scenario == "revoked":
        harness.rows[1].token_version += 1
    if scenario == "inactive":
        harness.rows[1].is_active = False
    with harness.client() as client:
        response = client.get(BASE + "/2", headers=token)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == expected
    assert response.headers["www-authenticate"] == "Bearer"
    assert "private-token" not in response.text
    assert ("detail", 2) not in harness.events


@pytest.mark.parametrize(
    "change,status,code",
    [
        ("version", 401, "TOKEN_REVOKED"),
        ("inactive", 401, "TOKEN_REVOKED"),
        ("missing", 401, "TOKEN_REVOKED"),
        ("role", 403, "FORBIDDEN"),
    ],
)
def test_actor_is_revalidated_under_lock_before_any_write(harness, change, status, code):
    def mutate():
        actor = harness.rows[1]
        if change == "role":
            actor.role = UserRole.AGENT
        elif change == "version":
            actor.token_version += 1
        elif change == "inactive":
            actor.is_active = False
        else:
            del harness.rows[1]

    harness.before_lock = mutate
    with harness.client() as client:
        result = client.patch(
            BASE + "/2/activation", json={"is_active": False}, headers=harness.bearer()
        )
    assert result.status_code == status and result.json()["error"]["code"] == code
    assert harness.events == [
        "session",
        ("auth_row", 1, False),
        "timeouts",
        ("advisory", {"namespace": 0x484C5044, "domain": 1}),
        ("lock_users", (1, 2)),
        "rollback",
    ]


@pytest.mark.parametrize("role", ["AGENT", "ADMIN"])
def test_create_user_matches_contract_and_stores_a_hash(harness, role):
    with harness.client() as client:
        response = client.post(BASE, json={**REGISTER, "role": role}, headers=harness.bearer())
    assert response.status_code == 201
    assert response.headers["location"] == BASE + "/4"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-request-id"]
    assert set(response.json()) == FIELDS
    assert response.json()["email"] == "nova@example.com"
    assert response.json()["is_active"] is True
    row = harness.rows[4]
    assert row.role == role and row.token_version == 1
    assert row.password_hash.startswith("$argon2id$") and PASSWORD_HASH.verify(
        PASSWORD, row.password_hash
    )
    assert not PASSWORD_HASH.verify(PASSWORD.strip(), row.password_hash)
    assert row.deactivated_at is None
    assert harness.events[-2:] == ["insert", "commit"]
    assert any(isinstance(e, tuple) and e[0] == "advisory" for e in harness.events) == (
        role == "ADMIN"
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"password": "private-password"},
        {**REGISTER, "unknown": "private-marker"},
        {**REGISTER, "name": "  "},
        {**REGISTER, "name": "Foo\x00Bar"},
        {**REGISTER, "name": "Foo\ud800Bar"},
        {**REGISTER, "name": "x" * 121},
        {**REGISTER, "email": "invalid-private-email"},
        {**REGISTER, "role": "admin"},
        {**REGISTER, "role": True},
        {**REGISTER, "password": "small-private"},
        {**REGISTER, "password": "z" * 129},
        {**REGISTER, "token_version": 1},
        {**REGISTER, "is_active": False},
    ],
)
def test_invalid_creation_is_redacted_and_does_not_write(harness, body):
    headers = {**harness.bearer(), "Content-Type": "application/json"}
    with harness.client() as client:
        response = client.post(BASE, content=dumps(body), headers=headers)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"][0]["field"] == "body"
    assert "private-" not in response.text and PASSWORD not in response.text
    assert "insert" not in harness.events


@pytest.mark.parametrize("operation", ["create", "update"])
def test_canonical_email_conflict_is_specific_and_has_rollback(harness, operation):
    headers = harness.bearer()
    with harness.client() as client:
        if operation == "create":
            result = client.post(
                BASE, headers=headers, json={**REGISTER, "email": " PESSOA2@EXAMPLE.COM "}
            )
        else:
            result = client.patch(
                BASE + "/3", headers=headers, json={"email": " PESSOA2@EXAMPLE.COM "}
            )
    assert result.status_code == 409 and result.json()["error"]["code"] == "EMAIL_ALREADY_EXISTS"
    assert "pessoa2@example.com" not in result.text and harness.events[-1] == "rollback"
    assert harness.rows[3].email == "pessoa3@example.com"


def test_detail_returns_inactive_user_in_utc_and_no_sensitive_fields(harness):
    harness.rows[2].is_active = False
    with harness.client() as client:
        result = client.get(BASE + "/2", headers=harness.bearer())
    assert result.status_code == 200 and set(result.json()) == FIELDS
    assert result.json()["is_active"] is False
    assert (
        result.json()["created_at"] == result.json()["updated_at"] == "2026-12-28T12:00:00.123456Z"
    )
    assert harness.events == ["session", ("auth_row", 1, False), ("detail", 2)]


@pytest.mark.parametrize(
    "id,status,code",
    [
        (str(MAX_USER_ID), 404, "USER_NOT_FOUND"),
        (str(MAX_USER_ID + 1), 422, "VALIDATION_ERROR"),
        ("0", 422, "VALIDATION_ERROR"),
        ("-1", 422, "VALIDATION_ERROR"),
        ("1.0", 422, "VALIDATION_ERROR"),
        ("+1", 422, "VALIDATION_ERROR"),
        ("\u0e51", 422, "VALIDATION_ERROR"),
        ("9" * 34, 422, "VALIDATION_ERROR"),
    ],
)
def test_detail_checks_decimal_bigint_and_missing_users(harness, id, status, code):
    with harness.client() as client:
        result = client.get(BASE + "/" + id, headers=harness.bearer())
    assert result.status_code == status and result.json()["error"]["code"] == code


def test_list_filters_order_pagination_and_empty_results(harness):
    harness.new_user(4, UserRole.AGENT)
    harness.new_user(5, UserRole.AGENT).is_active = False
    harness.rows[2].name = harness.rows[4].name = "Nome igual"
    with harness.client() as client:
        headers = harness.bearer()
        result = client.get(BASE, headers=headers)
        assert result.status_code == 200
        assert [x["id"] for x in result.json()["items"]] == [5, 4, 3, 2, 1]
        assert result.json()["pagination"] == {
            "page": 1,
            "page_size": 20,
            "total_items": 5,
            "total_pages": 1,
            "has_next": False,
            "has_previous": False,
        }
        active = client.get(
            BASE + "?role=AGENT&is_active=true&sort_by=name&sort_order=asc&page_size=1",
            headers=headers,
        )
        assert active.status_code == 200 and [x["id"] for x in active.json()["items"]] == [2]
        assert set(active.json()["items"][0]) == FIELDS
        assert active.json()["pagination"]["has_next"] is True
        inactive = client.get(
            BASE + "?role=AGENT&is_active=false&sort_by=id&page_size=100", headers=headers
        )
        assert [x["id"] for x in inactive.json()["items"]] == [5]
        empty = client.get(BASE + "?role=REQUESTER&is_active=false&page=2", headers=headers).json()
        assert empty["items"] == [] and empty["pagination"]["total_pages"] == 0
        assert empty["pagination"]["has_previous"] is False
        after = client.get(BASE + "?role=AGENT&page=2147483647", headers=headers).json()
    assert after["items"] == [] and after["pagination"]["total_items"] == 3
    assert after["pagination"]["has_previous"] is True
    assert "commit" not in harness.events


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page=-1",
        "page=2147483648",
        "page=1.0",
        "page_size=0",
        "page_size=101",
        "role=agent",
        "is_active=1",
        "is_active=True",
        "sort_by=token_version",
        "sort_order=DESC",
        "page=1&page=2",
        "search=private-marker",
    ],
)
def test_invalid_or_duplicate_list_filters_are_rejected(harness, query):
    with harness.client() as client:
        result = client.get(BASE + "?" + query, headers=harness.bearer())
    assert result.status_code == 422, result.text
    assert not any(isinstance(e, tuple) and e[0] == "list" for e in harness.events)
    assert "private-marker" not in result.text


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": None},
        {"email": None},
        {"id": 2},
        {"password": PASSWORD},
        {"password_hash": "private-hash"},
        {"role": "ADMIN"},
        {"token_version": 3},
        {"is_active": False},
        {"created_at": "2026-12-28"},
    ],
)
def test_profile_patch_rejects_empty_null_and_protected_fields(harness, body):
    with harness.client() as client:
        result = client.patch(BASE + "/2", json=body, headers=harness.bearer())
    assert result.status_code == 422, result.text
    assert "commit" not in harness.events and harness.rows[2].token_version == 1


def test_profile_update_revokes_only_on_effective_email_change(harness):
    agent = harness.bearer(2)
    headers = harness.bearer()
    with harness.client() as client:
        name = client.patch(BASE + "/2", headers=headers, json={"name": "Nome novo"})
        assert name.status_code == 200 and name.json()["email"] == "pessoa2@example.com"
        assert name.json()["updated_at"] != name.json()["created_at"]
        assert client.get(AUTH + "/me", headers=agent).status_code == 200
        canon = client.patch(BASE + "/2", headers=headers, json={"email": " PESSOA2@EXAMPLE.COM "})
        assert canon.json() == name.json()
        registered = client.patch(
            BASE + "/2", headers=headers, json={"email": " NOVO@EXAMPLE.COM "}
        )
        assert registered.status_code == 200 and registered.json()["name"] == "Nome novo"
        assert registered.json()["email"] == "novo@example.com"
        revoked = client.get(AUTH + "/me", headers=agent)
        assert revoked.json()["error"]["code"] == "TOKEN_REVOKED"
        login = client.post(
            AUTH + "/login", data={"username": " NOVO@EXAMPLE.COM ", "password": PASSWORD}
        )
    assert login.status_code == 200 and harness.rows[2].token_version == 2
    assert harness.tokens().validate(login.json()["access_token"]).token_version == 2


@pytest.mark.parametrize(
    "suffix,body", [("/role", {"role": "AGENT"}), ("/activation", {"is_active": False})]
)
def test_last_active_admin_is_protected(harness, suffix, body):
    harness.new_user(4, UserRole.ADMIN).is_active = False
    with harness.client() as client:
        response = client.patch(BASE + "/1" + suffix, json=body, headers=harness.bearer())
    assert response.status_code == 409 and response.json()["error"]["code"] == "LAST_ACTIVE_ADMIN"
    assert harness.events[-2:] == [("other_admin", 1), "rollback"]
    assert harness.rows[1].role == UserRole.ADMIN and harness.rows[1].is_active


@pytest.mark.parametrize(
    "suffix,body", [("/role", {"role": "ADMIN"}), ("/activation", {"is_active": False})]
)
def test_agent_with_active_tickets_cannot_be_made_ineligible(harness, suffix, body):
    harness.with_tickets.add(2)
    with harness.client() as client:
        response = client.patch(BASE + "/2" + suffix, json=body, headers=harness.bearer())
        assert (
            response.status_code == 409
            and response.json()["error"]["code"] == "USER_HAS_ACTIVE_TICKETS"
        )
        assert harness.rows[2].role == UserRole.AGENT and harness.rows[2].is_active
        harness.with_tickets.remove(2)
        allowed = client.patch(BASE + "/2" + suffix, json=body, headers=harness.bearer())
    assert allowed.status_code == 200 and harness.rows[2].token_version == 2


def test_promoted_admin_needs_new_token_and_role_noop_leaves_version(harness):
    prior = harness.bearer(3)
    with harness.client() as client:
        data = {"role": "ADMIN"}
        updated = client.patch(BASE + "/3/role", json=data, headers=harness.bearer())
        assert updated.status_code == 200 and updated.json()["role"] == "ADMIN"
        assert client.get(BASE, headers=prior).json()["error"]["code"] == "TOKEN_REVOKED"
        newer = harness.bearer(3)
        assert client.get(BASE, headers=newer).status_code == 200
        noop = client.patch(BASE + "/3/role", json=data, headers=newer)
    assert noop.json() == updated.json() and harness.rows[3].token_version == 2


def test_activation_preserves_password_and_old_token_stays_revoked(harness):
    token = harness.bearer(2)
    headers = harness.bearer()
    stored = harness.rows[2].password_hash
    with harness.client() as client:
        disabled = client.patch(BASE + "/2/activation", json={"is_active": False}, headers=headers)
        assert disabled.status_code == 200 and disabled.json()["is_active"] is False
        assert harness.rows[2].deactivated_at == harness.rows[2].updated_at
        noop = client.patch(BASE + "/2/activation", json={"is_active": False}, headers=headers)
        assert noop.json() == disabled.json() and harness.rows[2].token_version == 2
        login = client.post(
            AUTH + "/login", data={"username": "pessoa2@example.com", "password": PASSWORD}
        )
        assert login.status_code == 401
        enabled = client.patch(BASE + "/2/activation", json={"is_active": True}, headers=headers)
        assert enabled.status_code == 200 and enabled.json()["is_active"] is True
        assert client.get(AUTH + "/me", headers=token).json()["error"]["code"] == "TOKEN_REVOKED"
        change = client.post(
            AUTH + "/change-password",
            headers=harness.bearer(2),
            json={
                "current_password": PASSWORD,
                "new_password": NEXT_PASSWORD,
            },
        )
    assert change.status_code == 204 and harness.rows[2].token_version == 3
    assert harness.rows[2].deactivated_at is None and stored != harness.rows[2].password_hash


def test_target_is_rechecked_under_lock_and_admin_can_change_self_with_backup(harness):
    harness.new_user(4, UserRole.ADMIN)
    with harness.client() as client:
        headers = harness.bearer()
        own = client.patch(BASE + "/1/role", json={"role": "AGENT"}, headers=headers)
        assert own.status_code == 200 and own.json()["role"] == "AGENT"
        assert client.get(BASE, headers=headers).json()["error"]["code"] == "TOKEN_REVOKED"
        harness.before_lock = lambda: harness.rows.pop(2)
        result = client.patch(BASE + "/2", json={"name": "Novo nome"}, headers=harness.bearer(4))
    assert result.status_code == 404 and result.json()["error"]["code"] == "USER_NOT_FOUND"
    assert harness.events[-1] == "rollback"


@pytest.mark.parametrize(
    "sqlstate,constraint,table,status,unknown",
    [
        ("23505", "other_constraint", "users", 500, False),
        ("23505", "uq_users_email", "another_table", 500, False),
        ("23514", "uq_users_email", "users", 500, False),
        ("55P03", "", "users", 503, False),
        ("08006", "", "users", 503, True),
    ],
)
def test_failed_commit_rolls_back_and_redacts(
    harness, sqlstate, constraint, table, status, unknown
):
    error = IntegrityError if sqlstate.startswith("23") else OperationalError
    harness.session.commit.side_effect = error(
        "private SQL", {"param": "private-param"}, DriverError(sqlstate, constraint, table)
    )
    with harness.client() as client:
        result = client.patch(
            BASE + "/2", headers=harness.bearer(), json={"email": "test@example.com"}
        )
    assert result.status_code == status
    assert harness.rows[2].email == "pessoa2@example.com" and not harness.pending
    assert harness.events[-1] == "rollback" and harness.session.commit.call_count == 1
    logs = harness.logs.getvalue()
    assert ('"commit_outcome": "unknown"' in logs) == unknown
    for marker in ("private SQL", "private-param", "private-driver-message", "test@example.com"):
        assert marker not in result.text and marker not in logs


def test_precedence_duplicate_fields_and_openapi(harness):
    headers = {**harness.bearer(), "Content-Type": "application/json"}
    payload = '{"name":"Um nome","name":"Outro nome"}'
    with harness.client() as client:
        assert (
            client.patch(
                BASE + "/2", content="{", headers={"Content-Type": "application/json"}
            ).status_code
            == 400
        )
        assert (
            client.patch(
                BASE + "/2", content=payload, headers={"Content-Type": "application/json"}
            ).status_code
            == 401
        )
        assert client.patch(BASE + "/2", content=payload, headers=headers).status_code == 422
        assert client.patch(BASE + "/999/role", json={}, headers=headers).status_code == 404
        assert (
            client.patch(
                BASE + "/2/activation", json={"is_active": "true"}, headers=headers
            ).status_code
            == 422
        )
        assert (
            client.patch(
                BASE + "/2/role", json={"role": "ADMIN", "email": "a@example.com"}, headers=headers
            ).status_code
            == 422
        )
        assert client.get(BASE + "/2?role=AGENT", headers=headers).status_code == 422
        assert client.request("GET", BASE, json={"field": 1}, headers=headers).status_code == 422
        assert (
            client.request("GET", BASE + "/2", json={"field": 1}, headers=headers).status_code
            == 422
        )
        spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    operations = [
        op for path, methods in paths.items() if path.startswith(BASE) for op in methods.values()
    ]
    assert len(operations) == 6
    assert all(op["security"] == [{"HTTPBearer": []}] for op in operations)
    assert "Location" in paths[BASE]["post"]["responses"]["201"]["headers"]
    assert {"Cache-Control", "X-Request-ID", "X-Content-Type-Options"} <= set(
        paths[BASE]["get"]["responses"]["200"]["headers"]
    )
    assert {param["name"] for param in paths[BASE]["get"]["parameters"]} == {
        "page",
        "page_size",
        "role",
        "is_active",
        "sort_by",
        "sort_order",
    }
    properties = spec["components"]["schemas"]["UserResponse"]["properties"]
    assert set(properties) == FIELDS
