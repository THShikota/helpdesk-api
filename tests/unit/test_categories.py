from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta, timezone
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
from app.core.security.tokens import AccessTokens
from app.domain.enums import UserRole
from app.main import create_app
from app.models import Category, User
from app.repositories import categories, users

BASE = "/api/v1/categories"
NOW = datetime(2026, 12, 29, 8, tzinfo=timezone(timedelta(hours=-3)))
FIELDS = {"id", "name", "description", "is_active", "created_at", "updated_at"}


def record(id=5, *, name="Infra", description=None, active=True):
    return Category(
        id=id,
        name=name,
        description=description,
        is_active=active,
        created_at=NOW,
        updated_at=NOW,
        deactivated_at=None if active else NOW,
    )


def public(category):
    return {name: getattr(category, name) for name in FIELDS}


class DriverError(Exception):
    def __init__(self, state, *, table="categories", constraint="uq_categories_normalized_name"):
        super().__init__("private-driver-message")
        self.sqlstate = state
        self.diag = SimpleNamespace(table_name=table, constraint_name=constraint)


@pytest.fixture
def scenario(monkeypatch):
    key = SecretStr(urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))
    settings = Settings(
        environment="test",
        jwt_secret=key,
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-categories-unit",
    )
    tokens = AccessTokens(settings, clock=lambda: NOW)
    actor = User(
        id=1,
        name="Admin Teste",
        email="admin@example.com",
        role=UserRole.ADMIN,
        is_active=True,
        token_version=1,
    )
    session = Mock(spec=Session)
    mocks = Mock()
    mocks.get_user.return_value = actor
    mocks.lock_users.return_value = {1: actor}
    mocks.category_exists.return_value = True
    mocks.get_public_category.return_value = public(record())
    mocks.list_public_categories.return_value = 0, []
    mocks.lock_category.return_value = record()

    def add_category(_, *, name, description):
        return record(name=name, description=description)

    def update_category(_, id, fields):
        row = mocks.lock_category.return_value
        values = {"name": row.name, "description": row.description, **fields}
        changed = record(id, active=row.is_active, **values)
        changed.updated_at = NOW + timedelta(seconds=1)
        return changed

    def change_activation(_, id, *, is_active):
        row = record(id, active=is_active)
        row.updated_at = NOW + timedelta(seconds=1)
        return row

    mocks.add_category.side_effect = add_category
    mocks.update_category.side_effect = update_category
    mocks.change_activation.side_effect = change_activation
    mocks.attach_mock(session, "session")
    for module, names in (
        (users, ("get_user", "lock_users")),
        (
            categories,
            (
                "category_exists",
                "get_public_category",
                "list_public_categories",
                "lock_category",
                "add_category",
                "update_category",
                "change_activation",
            ),
        ),
    ):
        for name in names:
            monkeypatch.setattr(module, name, getattr(mocks, name))
    app = create_app(settings)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[_tokens] = lambda: tokens
    with TestClient(app, raise_server_exceptions=False) as client:
        client.headers["Authorization"] = "Bearer " + tokens.issue(1, 1)
        yield SimpleNamespace(
            client=client, actor=actor, mocks=mocks, session=session, settings=settings
        )


@pytest.mark.parametrize(
    ("values", "description"),
    [
        ({}, None),
        ({"description": None}, None),
        ({"description": ""}, ""),
        ({"description": "x" * 500}, "x" * 500),
    ],
)
def test_create_preserves_name_description_and_confirms_commit(scenario, values, description):
    name = "\u3000Cafe\u0301\u00a0"
    response = scenario.client.post(BASE, json={"name": name, **values})
    assert response.status_code == 201
    assert response.headers["Location"] == BASE + "/5"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Request-ID"]
    assert response.json() == {
        "id": 5,
        "name": name,
        "description": description,
        "is_active": True,
        "created_at": NOW.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "updated_at": NOW.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    scenario.mocks.add_category.assert_called_once_with(
        scenario.session, name=name, description=description
    )
    assert [call[0] for call in scenario.mocks.mock_calls] == [
        "get_user",
        "session.execute",
        "lock_users",
        "add_category",
        "session.commit",
    ]


@pytest.mark.parametrize("name", ["Áb", "😀" * 80])
def test_category_name_limits_are_inclusive(scenario, name):
    assert scenario.client.post(BASE, json={"name": name}).status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": "x"},
        {"name": "é" * 81},
        {"name": "\u00a0\u2007\u3000"},
        {"name": "a\x00b"},
        {"name": None},
        {"name": 12},
        {"name": "Rede", "description": "a" * 501},
        {"name": "Rede", "description": "x\x00y"},
        {"name": "Rede", "description": 2},
        {"name": "Rede", "unknown": True},
        {"name": "Rede", "is_active": False},
    ],
)
def test_invalid_creation_does_not_enter_write(scenario, body):
    response = scenario.client.post(BASE, json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    scenario.mocks.lock_users.assert_not_called()


def test_lone_surrogate_is_rejected(scenario):
    response = scenario.client.post(
        BASE, content=b'{"name":"x\\ud800"}', headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert "ud800" not in response.text


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("missing", "AUTHENTICATION_REQUIRED"),
        ("invalid", "INVALID_TOKEN"),
        ("expired", "TOKEN_EXPIRED"),
        ("revoked", "TOKEN_REVOKED"),
        ("inactive", "TOKEN_REVOKED"),
    ],
)
def test_authentication_precedes_category_access(scenario, state, code):
    client = scenario.client
    if state == "missing":
        del client.headers["Authorization"]
    elif state == "invalid":
        client.headers["Authorization"] = "Bearer invalid"
    elif state == "expired":
        old = AccessTokens(scenario.settings, clock=lambda: NOW - timedelta(days=1))
        client.headers["Authorization"] = "Bearer " + old.issue(1, 1)
    elif state == "revoked":
        scenario.actor.token_version = 2
    else:
        scenario.actor.is_active = False
    response = client.get(BASE + "/5")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == code
    scenario.mocks.get_public_category.assert_not_called()


@pytest.mark.parametrize("role", [UserRole.AGENT, UserRole.REQUESTER])
def test_roles_with_read_access_cannot_write_or_probe(scenario, role):
    scenario.actor.role = role
    for method, path in (("POST", ""), ("PATCH", "/5"), ("PATCH", "/5/activation")):
        response = scenario.client.request(method, BASE + path, json={})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
    scenario.mocks.category_exists.assert_not_called()
    scenario.mocks.lock_users.assert_not_called()
    assert scenario.client.get(BASE + "/5").status_code == 200
    scenario.mocks.get_public_category.assert_called_once_with(
        scenario.session, 5, include_inactive=False
    )


@pytest.mark.parametrize(
    ("replacement", "status", "code"),
    [
        (None, 401, "TOKEN_REVOKED"),
        ({"is_active": False}, 401, "TOKEN_REVOKED"),
        ({"token_version": 2}, 401, "TOKEN_REVOKED"),
        ({"role": UserRole.AGENT}, 403, "FORBIDDEN"),
    ],
)
def test_administrator_revalidated_before_locking_category(scenario, replacement, status, code):
    if replacement is None:
        scenario.mocks.lock_users.return_value = {}
    else:
        fields = {"is_active": True, "token_version": 1, "role": UserRole.ADMIN}
        scenario.mocks.lock_users.return_value = {1: User(**(fields | replacement))}
    response = scenario.client.patch(BASE + "/5", json={"name": "Nova rede"})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    scenario.mocks.lock_category.assert_not_called()
    scenario.session.rollback.assert_called_once_with()
    scenario.session.commit.assert_not_called()


def test_detail_missing_invisible_and_invalid_id(scenario):
    scenario.mocks.get_public_category.side_effect = [public(record(active=False)), None, None]
    assert scenario.client.get(BASE + "/5").json()["is_active"] is False
    scenario.actor.role = UserRole.AGENT
    invisible = scenario.client.get(BASE + "/5?extra=ignored")
    missing = scenario.client.get(BASE + "/6")
    assert invisible.status_code == missing.status_code == 404
    assert {
        key: value for key, value in invisible.json()["error"].items() if key != "request_id"
    } == {key: value for key, value in missing.json()["error"].items() if key != "request_id"}
    assert missing.json()["error"]["code"] == "CATEGORY_NOT_FOUND"
    for invalid in ("0", "-1", "1e0", "9223372036854775808"):
        assert scenario.client.get(f"{BASE}/{invalid}").status_code == 422


def test_list_passes_pagination_filters_and_visibility_before_building_response(scenario):
    scenario.mocks.list_public_categories.return_value = 1, [public(record())]
    response = scenario.client.get(BASE)
    assert response.status_code == 200
    assert response.json()["pagination"] == {
        "page": 1,
        "page_size": 20,
        "total_items": 1,
        "total_pages": 1,
        "has_next": False,
        "has_previous": False,
    }
    args, kwargs = scenario.mocks.list_public_categories.call_args
    assert args[1].model_dump() == {
        "page": 1,
        "page_size": 20,
        "sort_by": "created_at",
        "sort_order": "desc",
        "is_active": None,
    }
    assert kwargs == {"include_inactive": True}
    scenario.mocks.list_public_categories.return_value = 22, []
    response = scenario.client.get(BASE + "?page=4&page_size=10&sort_by=name&sort_order=asc")
    assert response.json() == {
        "items": [],
        "pagination": {
            "page": 4,
            "page_size": 10,
            "total_items": 22,
            "total_pages": 3,
            "has_next": False,
            "has_previous": True,
        },
    }
    scenario.actor.role = UserRole.REQUESTER
    scenario.mocks.list_public_categories.return_value = 0, []
    response = scenario.client.get(BASE + "?is_active=false&page=2&page_size=100&sort_by=id")
    assert response.json()["pagination"]["has_previous"] is False
    args, kwargs = scenario.mocks.list_public_categories.call_args
    assert args[1].is_active is False
    assert args[1].sort_by == "id"
    assert kwargs == {"include_inactive": False}


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page=2147483648",
        "page_size=101",
        "page_size=0",
        "sort_by=description",
        "sort_order=ASC",
        "is_active=1",
        "is_active=true&is_active=false",
        "extra=2",
    ],
)
def test_invalid_list_filters(scenario, query):
    assert scenario.client.get(BASE + "?" + query).status_code == 422
    scenario.mocks.list_public_categories.assert_not_called()


def test_rejects_unexpected_query_body_and_duplicate_json(scenario):
    assert scenario.client.get(BASE + "/5?sort_by=id").status_code == 422
    for path in ("", "/5"):
        assert scenario.client.request("GET", BASE + path, json={}).status_code == 422
    assert scenario.client.post(BASE + "?is_active=false", json={"name": "Rede"}).status_code == 422
    response = scenario.client.patch(
        BASE + "/5",
        content='{"name":"Rede","name":"Infra"}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    scenario.mocks.lock_users.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": None},
        {"name": ""},
        {"id": 1},
        {"is_active": True},
        {"updated_at": "2026-01-01T00:00:00Z"},
        {"deactivated_at": None},
    ],
)
def test_invalid_partial_edits(scenario, body):
    assert scenario.client.patch(BASE + "/5", json=body).status_code == 422
    scenario.mocks.lock_users.assert_not_called()


def test_partial_edit_preserves_omitted_fields_and_handles_noops(scenario):
    before = record(description="original")
    scenario.mocks.lock_category.return_value = before
    response = scenario.client.patch(BASE + "/5", json={"name": "Infra"})
    assert response.json()["updated_at"] == response.json()["created_at"]
    scenario.mocks.update_category.assert_not_called()
    response = scenario.client.patch(BASE + "/5", json={"description": None})
    assert response.json()["description"] is None
    assert response.json()["name"] == before.name
    scenario.mocks.update_category.assert_called_once_with(
        scenario.session, 5, {"description": None}
    )
    response = scenario.client.patch(BASE + "/5", json={"name": "Rede"})
    assert response.json()["description"] == "original"
    assert response.json()["updated_at"] != response.json()["created_at"]
    calls = [call[0] for call in scenario.mocks.mock_calls]
    assert calls[-4:] == ["lock_users", "lock_category", "update_category", "session.commit"]


def test_edit_checks_existence_before_validation_and_after_lock(scenario):
    scenario.mocks.category_exists.return_value = False
    response = scenario.client.patch(BASE + "/5", json={})
    assert response.status_code == 404
    scenario.mocks.lock_users.assert_not_called()
    scenario.mocks.category_exists.return_value = True
    scenario.mocks.lock_category.return_value = None
    response = scenario.client.patch(BASE + "/5", json={"name": "Rede"})
    assert response.status_code == 404
    scenario.session.rollback.assert_called_once_with()
    scenario.session.commit.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"is_active": "false"},
        {"is_active": 1},
        {"is_active": None},
        {"is_active": False, "name": "Rede"},
    ],
)
def test_activation_requires_strict_boolean(scenario, body):
    assert scenario.client.patch(BASE + "/5/activation", json=body).status_code == 422
    scenario.mocks.change_activation.assert_not_called()


def test_activation_changes_state_without_timestamp_churn_on_repetition(scenario):
    response = scenario.client.patch(BASE + "/5/activation", json={"is_active": True})
    assert response.json()["created_at"] == response.json()["updated_at"]
    scenario.mocks.change_activation.assert_not_called()
    response = scenario.client.patch(BASE + "/5/activation", json={"is_active": False})
    assert response.status_code == 200
    assert response.json()["is_active"] is False
    assert "deactivated_at" not in response.json()
    scenario.mocks.lock_category.return_value = record(active=False)
    response = scenario.client.patch(BASE + "/5/activation", json={"is_active": True})
    assert response.json()["is_active"] is True
    assert scenario.mocks.change_activation.call_count == 2


@pytest.mark.parametrize(
    ("method", "path", "mutation"),
    [
        ("POST", "", "add_category"),
        ("PATCH", "/5", "update_category"),
    ],
)
def test_only_the_identified_unique_index_is_a_conflict(scenario, method, path, mutation):
    operation = getattr(scenario.mocks, mutation)
    for driver, status, code in [
        (DriverError("23505"), 409, "CATEGORY_ALREADY_EXISTS"),
        (DriverError("23505", constraint="other"), 500, "INTERNAL_SERVER_ERROR"),
        (DriverError("23505", table="users"), 500, "INTERNAL_SERVER_ERROR"),
        (DriverError("23514"), 500, "INTERNAL_SERVER_ERROR"),
    ]:
        operation.side_effect = IntegrityError("private-statement", {}, driver)
        response = scenario.client.request(method, BASE + path, json={"name": "Rede"})
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        assert "private-" not in response.text
    assert scenario.session.rollback.call_count == 4
    scenario.session.commit.assert_not_called()


@pytest.mark.parametrize("state", ["55P03", "08006"])
def test_failed_commit_returns_no_success_location_and_has_no_retry(scenario, state):
    scenario.session.commit.side_effect = OperationalError(
        "private-statement", {}, DriverError(state)
    )
    response = scenario.client.post(BASE, json={"name": "Rede"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "private-" not in response.text
    assert "Location" not in response.headers
    scenario.session.commit.assert_called_once_with()
    scenario.session.rollback.assert_called_once_with()


def test_categories_openapi_uses_bearer_and_contract_schemas(scenario):
    schema = scenario.client.get("/openapi.json").json()
    paths = schema["paths"]
    components = schema["components"]["schemas"]
    assert set(paths[BASE]) == {"get", "post"}
    assert set(paths[BASE + "/{id}"]) == {"get", "patch"}
    assert set(paths[BASE + "/{id}/activation"]) == {"patch"}
    for path, method, success, body, specific in [
        (BASE, "post", "201", "CategoryCreate", {"403", "409"}),
        (BASE, "get", "200", None, set()),
        (BASE + "/{id}", "get", "200", None, {"404"}),
        (BASE + "/{id}", "patch", "200", "CategoryPatch", {"403", "404", "409"}),
        (BASE + "/{id}/activation", "patch", "200", "CategoryActivationPatch", {"403", "404"}),
    ]:
        operation = paths[path][method]
        assert operation["security"] == [{"HTTPBearer": []}]
        responses = operation["responses"]
        assert (
            set(responses) == {success, "400", "401", "413", "415", "422", "500", "503"} | specific
        )
        assert "WWW-Authenticate" in responses["401"]["headers"]
        for status, item in responses.items():
            assert {"Cache-Control", "X-Request-ID", "X-Content-Type-Options"} <= set(
                item["headers"]
            )
            model = item["content"]["application/json"]["schema"]["$ref"]
            if status == success:
                assert model.endswith(
                    "/CategoriesPage" if method == "get" and path == BASE else "/CategoryResponse"
                )
            else:
                assert model.endswith("/ErrorEnvelope")
        if body:
            request_body = operation["requestBody"]
            assert request_body["required"] is True
            assert request_body["content"]["application/json"]["schema"]["$ref"].endswith(
                "/" + body
            )
        else:
            assert "requestBody" not in operation
    assert "Location" in paths[BASE]["post"]["responses"]["201"]["headers"]
    assert set(components["CategoryResponse"]["properties"]) == FIELDS
    assert components["CategoryCreate"]["required"] == ["name"]
    assert components["CategoryPatch"]["minProperties"] == 1
    assert components["CategoryActivationPatch"]["required"] == ["is_active"]
    parameters = {
        parameter["name"]: parameter["schema"] for parameter in paths[BASE]["get"]["parameters"]
    }
    assert parameters["sort_by"]["enum"] == ["created_at", "id", "name"]
    assert parameters["page"]["default"] == 1
    assert parameters["page_size"]["default"] == 20
    assert parameters["page_size"]["maximum"] == 100
