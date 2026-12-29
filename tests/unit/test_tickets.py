from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.api.dependencies import get_session
from app.api.v1.auth import _tokens
from app.core.config import Settings
from app.core.security.tokens import AccessTokens
from app.domain.enums import HistoryEvent, TicketPriority, TicketStatus, UserRole
from app.main import create_app
from app.models import Category, SLAPolicy, Ticket, User
from app.repositories import categories, ticket_events, tickets, users

BASE = "/api/v1/tickets"
NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
CREATE = {"title": "Falha na rede", "description": "Equipamento sem conexão.", "category_id": 7}


@pytest.fixture
def scenario(monkeypatch):
    secret = SecretStr(urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))
    settings = Settings(
        environment="test",
        jwt_secret=secret,
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-ticket-tests",
    )
    tokens = AccessTokens(settings, clock=lambda: NOW)
    actor = User(
        id=1,
        name="Pessoa",
        email="pessoa@example.com",
        role=UserRole.REQUESTER,
        is_active=True,
        token_version=1,
    )
    ticket = Ticket(
        id=42,
        **CREATE,
        status=TicketStatus.OPEN,
        priority=TicketPriority.HIGH,
        requester_id=actor.id,
        created_at=NOW,
        updated_at=NOW,
    )
    session = Mock(spec=Session)
    repos = Mock()
    repos.attach_mock(session, "session")
    repos.get_user.return_value = actor
    repos.get_edit_target.return_value = ticket
    repos.lock_category.return_value = Category(id=7, name="Rede", is_active=True)
    repos.operation_time.return_value = NOW
    repos.opening_time.return_value = NOW
    repos.policy_at.return_value = SLAPolicy(id=3)

    def create_ticket(_, data, requester_id, at):
        ticket.priority = data.priority
        ticket.requester_id = requester_id
        ticket.created_at = at
        return ticket

    repos.add_ticket.side_effect = create_ticket

    def public_ticket(*_):
        return {
            "id": 42,
            "title": ticket.title,
            "description": ticket.description,
            "status": ticket.status,
            "priority": ticket.priority,
            "requester": {"id": ticket.requester_id, "name": "Pessoa"},
            "assigned_agent": None
            if ticket.assigned_agent_id is None
            else {
                "id": ticket.assigned_agent_id,
                "name": "Analista",
            },
            "category": {"id": ticket.category_id, "name": "Rede"},
            "resolution_description": None,
            "created_at": NOW,
            "updated_at": NOW,
            "resolved_at": None,
            "closed_at": None,
            "canceled_at": None,
        }

    repos.get_public_ticket.side_effect = public_ticket
    repos.list_public_tickets.return_value = 1, [public_ticket()]
    for module, functions in (
        (users, ("get_user",)),
        (categories, ("lock_category",)),
        (
            tickets,
            (
                "get_edit_target",
                "get_public_ticket",
                "list_public_tickets",
                "add_ticket",
                "update_ticket",
            ),
        ),
        (
            ticket_events,
            ("operation_time", "opening_time", "policy_at", "add_initial_sla", "add_history"),
        ),
    ):
        for name in functions:
            monkeypatch.setattr(module, name, getattr(repos, name))
    app = create_app(settings)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[_tokens] = lambda: tokens
    with TestClient(app, raise_server_exceptions=False) as client:
        client.headers["Authorization"] = f"Bearer {tokens.issue(1, 1)}"
        yield SimpleNamespace(
            client=client,
            repos=repos,
            session=session,
            actor=actor,
            ticket=ticket,
            settings=settings,
        )


@pytest.mark.parametrize(
    ("role", "priority"),
    [
        (UserRole.REQUESTER, TicketPriority.LOW),
        (UserRole.AGENT, TicketPriority.MEDIUM),
        (UserRole.ADMIN, TicketPriority.HIGH),
        (UserRole.REQUESTER, TicketPriority.CRITICAL),
    ],
)
def test_open_uses_persisted_identity_policy_and_one_transaction(scenario, role, priority):
    scenario.actor.role = role
    response = scenario.client.post(BASE, json={**CREATE, "priority": priority})
    assert response.status_code == 201
    assert response.headers["Location"] == BASE + "/42"
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["requester"] == {"id": 1, "name": "Pessoa"}
    assert payload["assigned_agent"] is None and payload["status"] == "OPEN"
    assert payload["priority"] == priority.value
    assert payload["created_at"] == "2026-12-29T12:00:00Z"
    assert set(payload) == {
        "id",
        "title",
        "description",
        "status",
        "priority",
        "requester",
        "assigned_agent",
        "category",
        "resolution_description",
        "created_at",
        "updated_at",
        "resolved_at",
        "closed_at",
        "canceled_at",
    }
    repos, session = scenario.repos, scenario.session
    repos.policy_at.assert_called_once_with(session, priority, NOW)
    assert repos.add_ticket.call_args.args[2:] == (1, NOW)
    repos.add_initial_sla.assert_called_once_with(session, 42, repos.policy_at.return_value, NOW)
    repos.add_history.assert_called_once_with(
        session,
        ticket_id=42,
        actor_id=1,
        event=HistoryEvent.TICKET_CREATED,
        at=NOW,
        previous=None,
        current={"status": "OPEN", "priority": priority.value, "category_id": 7},
    )
    assert [entry[0] for entry in repos.mock_calls] == [
        "get_user",
        "session.execute",
        "session.execute",
        "get_user",
        "lock_category",
        "opening_time",
        "policy_at",
        "add_ticket",
        "add_initial_sla",
        "add_history",
        "session.flush",
        "get_public_ticket",
        "session.commit",
    ]
    assert "pg_advisory_xact_lock_shared" in str(session.execute.call_args.args[0])


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "xxxx"},
        {"title": "😀" * 151},
        {"title": "\u3000" * 6},
        {"description": "x" * 9},
        {"description": "x" * 5001},
        {"description": "x\0" * 5},
        {"priority": "high"},
        {"category_id": "7"},
        {"category_id": True},
        {"category_id": 0},
        {"category_id": 9223372036854775808},
        {"requester_id": 99},
        {"assigned_agent_id": None},
        {"status": "OPEN"},
        {"updated_at": None},
        {"history": []},
        {"unknown": 4},
    ],
)
def test_invalid_opening_never_enters_write(scenario, fields):
    response = scenario.client.post(BASE, json={**CREATE, "priority": "HIGH", **fields})
    assert response.status_code == 422
    scenario.repos.add_ticket.assert_not_called()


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
def test_authentication_precedes_ticket_selection(scenario, state, code):
    if state == "missing":
        del scenario.client.headers["Authorization"]
    elif state == "invalid":
        scenario.client.headers["Authorization"] = "Bearer invalid"
    elif state == "expired":
        old = AccessTokens(scenario.settings, clock=lambda: NOW - timedelta(days=1))
        scenario.client.headers["Authorization"] = f"Bearer {old.issue(1, 1)}"
    elif state == "revoked":
        scenario.actor.token_version = 2
    else:
        scenario.actor.is_active = False
    response = scenario.client.get(BASE + "/42")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == code
    scenario.repos.get_public_ticket.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        ("missing_category", 404, "CATEGORY_NOT_FOUND"),
        ("inactive_category", 409, "CATEGORY_INACTIVE"),
        ("missing_policy", 503, "SERVICE_UNAVAILABLE"),
        ("add_initial_sla", 500, "INTERNAL_SERVER_ERROR"),
        ("add_history", 500, "INTERNAL_SERVER_ERROR"),
        ("commit", 503, "SERVICE_UNAVAILABLE"),
        ("revocation", 401, "TOKEN_REVOKED"),
    ],
)
def test_opening_rolls_back_and_sanitizes_failures(scenario, failure, status, code):
    repos, session = scenario.repos, scenario.session
    if failure == "missing_category":
        repos.lock_category.return_value = None
    elif failure == "inactive_category":
        repos.lock_category.return_value.is_active = False
    elif failure == "missing_policy":
        repos.policy_at.return_value = None
    elif failure == "revocation":
        repos.get_user.side_effect = [scenario.actor, None]
    elif failure == "commit":
        session.commit.side_effect = OperationalError(
            "private SQL", {}, Exception("private driver")
        )
    else:
        getattr(repos, failure).side_effect = IntegrityError("private SQL", {}, Exception("driver"))
    response = scenario.client.post(BASE, json={**CREATE, "priority": "HIGH"})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "private" not in response.text and "Location" not in response.headers
    session.rollback.assert_called_once_with()
    assert session.commit.call_count == (failure == "commit")
    assert repos.add_ticket.call_count <= 1


@pytest.mark.parametrize("role", list(UserRole))
def test_list_and_detail_forward_current_role_and_safe_projection(scenario, role):
    scenario.actor.role = role
    query = (
        "?status=OPEN&priority=HIGH&category_id=7&requester_id=1&assigned_agent_id=2"
        "&unassigned=false&search=%20rede%25%20&created_from=2026-12-29T08:00:00-03:00"
        "&created_to=2026-12-29T13:00:00Z&sort_by=priority&sort_order=asc"
    )
    response = scenario.client.get(BASE + query)
    assert response.status_code == 200
    _, filters, actor_id, current_role = scenario.repos.list_public_tickets.call_args.args
    assert (actor_id, current_role) == (1, role)
    assert (filters.status, filters.priority, filters.category_id, filters.requester_id) == (
        TicketStatus.OPEN,
        TicketPriority.HIGH,
        7,
        1,
    )
    assert (filters.assigned_agent_id, filters.unassigned, filters.search) == (2, False, "rede%")
    assert filters.created_from == NOW - timedelta(hours=1)
    assert filters.created_to == NOW + timedelta(hours=1)
    assert (filters.sort_by, filters.sort_order) == ("priority", "asc")
    assert response.json()["pagination"]["page_size"] == 20
    assert scenario.client.get(BASE + "/42").json() == response.json()["items"][0]
    scenario.repos.get_public_ticket.assert_called_once_with(scenario.session, 42, 1, role)


@pytest.mark.parametrize(
    "query",
    [
        "unassigned=true&assigned_agent_id=2",
        "created_from=2026-12-29",
        "created_to=2026-12-29T00:00:00",
        "created_to=2026-12-29T00:00:00.1234567Z",
        "created_to=2026-12-29T00:00:00%2B01:60",
        "created_from=2026-12-30T00:00:00Z&created_to=2026-12-29T00:00:00Z",
        "search=%20",
        "search=" + ("a" * 151),
        "status=WAITING",
        "priority=urgent",
        "sort_by=title",
        "page_size=101",
        "page=1&page=2",
        "extra=yes",
        "category_id=1.0",
    ],
)
def test_invalid_filters_do_not_query_database(scenario, query):
    assert scenario.client.get(BASE + "?" + query).status_code == 422
    scenario.repos.list_public_tickets.assert_not_called()


def test_missing_tickets_and_invalid_read_inputs(scenario):
    scenario.repos.list_public_tickets.return_value = 2, []
    page = scenario.client.get(BASE + "?page=10&page_size=1").json()
    assert page["items"] == []
    assert page["pagination"] == {
        "page": 10,
        "page_size": 1,
        "total_items": 2,
        "total_pages": 2,
        "has_next": False,
        "has_previous": True,
    }
    assert scenario.client.get(BASE + "/0").status_code == 422
    assert scenario.client.get(BASE + "/42?search=rede").status_code == 422
    assert scenario.client.request("GET", BASE, json={}).status_code == 422
    scenario.repos.get_public_ticket.side_effect = None
    scenario.repos.get_public_ticket.return_value = None
    for resource in ("/42", "/999"):
        response = scenario.client.get(BASE + resource)
        assert response.status_code == 404
        error = response.json()["error"]
        assert error["code"] == "TICKET_NOT_FOUND"
        assert error["message"] == "O chamado solicitado não foi encontrado."


@pytest.mark.parametrize(
    ("role", "owner", "assignee", "state", "status"),
    [
        (UserRole.REQUESTER, 1, None, TicketStatus.OPEN, 200),
        (UserRole.AGENT, 1, None, TicketStatus.OPEN, 200),
        (UserRole.AGENT, 2, 1, TicketStatus.IN_PROGRESS, 200),
        (UserRole.ADMIN, 2, 3, TicketStatus.WAITING_REQUESTER, 200),
        (UserRole.AGENT, 2, 3, TicketStatus.OPEN, 403),
        (UserRole.REQUESTER, 1, 3, TicketStatus.OPEN, 409),
        (UserRole.AGENT, 1, 3, TicketStatus.WAITING_REQUESTER, 409),
        (UserRole.AGENT, 2, 1, TicketStatus.RESOLVED, 409),
        (UserRole.ADMIN, 1, 3, TicketStatus.CLOSED, 409),
        (UserRole.REQUESTER, 1, None, TicketStatus.CANCELED, 409),
    ],
)
def test_edit_permissions_and_public_history(scenario, role, owner, assignee, state, status):
    scenario.actor.role = role
    scenario.ticket.requester_id = owner
    scenario.ticket.assigned_agent_id = assignee
    scenario.ticket.status = state
    response = scenario.client.patch(BASE + "/42", json={"title": "Falha de DNS"})
    assert response.status_code == status
    if status == 200:
        assert scenario.repos.get_edit_target.call_args_list == [
            call(scenario.session, 42, 1, role, lock=False),
            call(scenario.session, 42, 1, role, lock=True),
        ]
        scenario.repos.add_history.assert_called_once_with(
            scenario.session,
            ticket_id=42,
            actor_id=1,
            event=HistoryEvent.TICKET_UPDATED,
            at=NOW,
            previous={"title": "Falha na rede"},
            current={"title": "Falha de DNS"},
        )
    else:
        scenario.repos.update_ticket.assert_not_called()
        scenario.repos.add_history.assert_not_called()
        assert response.json()["error"]["code"] == (
            "FORBIDDEN" if status == 403 else "TICKET_NOT_EDITABLE"
        )


def test_reclassification_checks_effective_change_and_lock_order(scenario):
    repos = scenario.repos
    repos.lock_category.return_value.is_active = False
    response = scenario.client.patch(BASE + "/42", json={"category_id": 7})
    assert response.status_code == 200 and response.json()["updated_at"] == "2026-12-29T12:00:00Z"
    repos.update_ticket.assert_not_called()
    repos.add_history.assert_not_called()
    response = scenario.client.patch(BASE + "/42", json={"category_id": 8})
    assert response.status_code == 409 and response.json()["error"]["code"] == "CATEGORY_INACTIVE"
    repos.lock_category.return_value = None
    response = scenario.client.patch(BASE + "/42", json={"category_id": 8})
    assert response.status_code == 404 and response.json()["error"]["code"] == "CATEGORY_NOT_FOUND"
    repos.lock_category.return_value = Category(id=8, name="Outra", is_active=True)
    repos.reset_mock()
    response = scenario.client.patch(BASE + "/42", json={"category_id": 8})
    assert response.status_code == 200
    assert [entry[0] for entry in repos.mock_calls][2:6] == [
        "session.execute",
        "get_user",
        "lock_category",
        "get_edit_target",
    ]
    assert repos.add_history.call_args.kwargs["previous"] == {"category_id": 7}
    assert repos.add_history.call_args.kwargs["current"] == {"category_id": 8}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"description": None},
        {"title": None},
        {"category_id": None},
        {"id": 1},
        {"assigned_agent_id": 2},
        {"priority": "LOW"},
        {"status": "OPEN"},
    ],
)
def test_invalid_patches_never_write(scenario, body):
    assert scenario.client.patch(BASE + "/42", json=body).status_code == 422
    scenario.repos.update_ticket.assert_not_called()


def test_edit_rechecks_identity_target_and_rolls_back_if_history_fails(scenario):
    repos = scenario.repos
    repos.get_user.side_effect = [scenario.actor, None]
    assert scenario.client.patch(BASE + "/42", json={"title": "Outra falha"}).status_code == 401
    repos.get_user.side_effect = None
    repos.get_edit_target.side_effect = [scenario.ticket, None]
    assert scenario.client.patch(BASE + "/42", json={"title": "Outra falha"}).status_code == 404
    repos.get_edit_target.side_effect = None
    repos.add_history.side_effect = IntegrityError("privado", {}, Exception("driver"))
    response = scenario.client.patch(BASE + "/42", json={"title": "Outra falha"})
    assert response.status_code == 500 and "privado" not in response.text
    assert scenario.session.rollback.call_count == 3
    repos.update_ticket.assert_called_once()
    scenario.session.commit.assert_not_called()


def test_openapi_and_duplicate_json(scenario):
    contract = scenario.client.get("/openapi.json").json()
    paths = contract["paths"]
    assert set(paths[BASE]) == {"get", "post"}
    assert set(paths[BASE + "/{id}"]) == {"get", "patch"}
    for path, method, success, errors in [
        (BASE, "get", "200", set()),
        (BASE, "post", "201", {"404", "409"}),
        (BASE + "/{id}", "get", "200", {"404"}),
        (BASE + "/{id}", "patch", "200", {"403", "404", "409"}),
    ]:
        operation = paths[path][method]
        assert operation["security"] == [{"HTTPBearer": []}]
        responses = operation["responses"]
        assert set(responses) == {success, "400", "401", "413", "415", "422", "500", "503"} | errors
        assert "WWW-Authenticate" in responses["401"]["headers"]
        assert "Cache-Control" in responses[success]["headers"]
        assert "X-Request-ID" in responses[success]["headers"]
    assert "Location" in paths[BASE]["post"]["responses"]["201"]["headers"]
    assert contract["components"]["schemas"]["TicketPatch"]["minProperties"] == 1
    response = scenario.client.patch(
        BASE + "/42",
        content='{"title":"Rede A","title":"Rede B"}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    scenario.repos.update_ticket.assert_not_called()
