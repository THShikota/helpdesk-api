from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.api.dependencies import get_session
from app.api.v1.auth import _tokens
from app.core.config import Settings
from app.core.security.tokens import AccessTokens
from app.domain.enums import HistoryEvent, TicketPriority, TicketStatus, UserRole
from app.main import create_app
from app.models import SLAPolicy, Ticket, TicketSLA, User
from app.repositories import ticket_events, tickets, users

BASE = "/api/v1/tickets/42"
OPENED = datetime(2026, 12, 29, 12, tzinfo=UTC)
NOW = OPENED + timedelta(days=1)
REASON = "Redistribuição da fila de suporte."


@pytest.fixture
def scenario(monkeypatch):
    secret = SecretStr(urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))
    settings = Settings(
        environment="test",
        jwt_secret=secret,
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="ticket-ops",
    )
    tokens = AccessTokens(settings, clock=lambda: NOW)
    actors = {
        id: User(
            id=id,
            name=f"Pessoa {id}",
            email=f"test{id}@example.com",
            is_active=True,
            token_version=1,
            role=role,
        )
        for id, role in enumerate(
            [UserRole.AGENT, UserRole.AGENT, UserRole.ADMIN, UserRole.REQUESTER], start=1
        )
    }
    active = Ticket(
        id=42,
        title="Conexão indisponível",
        description="Rede de trabalho sem acesso",
        status=TicketStatus.OPEN,
        priority=TicketPriority.MEDIUM,
        requester_id=4,
        category_id=7,
        created_at=OPENED,
        updated_at=OPENED,
    )
    sla = TicketSLA(
        ticket_id=42,
        response_policy_id=10,
        resolution_policy_id=10,
        first_response_due_at=OPENED + timedelta(minutes=240),
        resolution_due_at=OPENED + timedelta(minutes=2880),
        created_at=OPENED,
        updated_at=OPENED,
    )
    session = Mock(spec=Session)
    mock = Mock()
    mock.attach_mock(session, "session")
    mock.get_user.side_effect = lambda _, id, **kwargs: actors.get(id)
    mock.lock_users.side_effect = lambda _, *ids: {i: actors[i] for i in ids if i in actors}
    mock.get_edit_target.return_value = active
    mock.lock_sla.return_value = sla
    mock.policy_at.return_value = SLAPolicy(
        id=20, first_response_minutes=30, resolution_minutes=240
    )
    mock.operation_time.return_value = NOW

    def update(_, id, changes, at):
        for field, value in changes.items():
            setattr(active, field, value)
        active.updated_at = at

    def assign(_, id, agent_id, *, self_assignment):
        update(_, id, {"assigned_at": NOW, "assigned_agent_id": agent_id}, NOW)
        return NOW

    def public(*args):
        fields = (
            "id",
            "title",
            "description",
            "status",
            "priority",
            "created_at",
            "updated_at",
            "resolution_description",
            "resolved_at",
            "closed_at",
            "canceled_at",
        )
        return {
            **{key: getattr(active, key) for key in fields},
            "requester": {"id": active.requester_id, "name": "Solicitante"},
            "category": {"id": 7, "name": "Rede"},
            "assigned_agent": None
            if active.assigned_agent_id is None
            else {
                "id": active.assigned_agent_id,
                "name": "Pessoa analista",
            },
        }

    mock.assign_unassigned.side_effect = assign
    mock.update_ticket.side_effect = update
    mock.get_public_ticket.side_effect = public
    for module, names in (
        (users, ("get_user", "lock_users")),
        (tickets, ("get_edit_target", "assign_unassigned", "get_public_ticket", "update_ticket")),
        (ticket_events, ("lock_sla", "policy_at", "operation_time", "add_history")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, getattr(mock, name))
    app = create_app(settings)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[_tokens] = lambda: tokens
    with TestClient(app, raise_server_exceptions=False) as client:

        def as_actor(id, version=1):
            client.headers["Authorization"] = f"Bearer {tokens.issue(id, version)}"

        as_actor(3)
        yield SimpleNamespace(
            client=client,
            as_actor=as_actor,
            people=actors,
            ticket=active,
            sla=sla,
            mock=mock,
            session=session,
        )


def test_agent_and_admin_assign_without_touching_sla(scenario):
    for actor, requester, body, assignee in (
        (1, 1, {}, 1),
        (2, 4, None, 2),
        (3, 4, {"agent_id": 1}, 1),
    ):
        scenario.as_actor(actor)
        scenario.ticket.requester_id = requester
        scenario.ticket.assigned_agent_id = None
        scenario.mock.reset_mock()
        kw = {} if body is None else {"json": body}
        result = scenario.client.post(BASE + "/assign", **kw)
        assert result.status_code == 200
        assert result.json()["assigned_agent"]["id"] == assignee
        assert result.json()["status"] == "OPEN" and result.json()["priority"] == "MEDIUM"
        assert scenario.ticket.assigned_at == NOW
        assert result.headers["Cache-Control"] == "no-store"
        scenario.mock.assign_unassigned.assert_called_once_with(
            scenario.session,
            42,
            assignee,
            self_assignment=actor != 3,
        )
        scenario.mock.add_history.assert_called_once_with(
            scenario.session,
            ticket_id=42,
            actor_id=actor,
            event=HistoryEvent.TICKET_ASSIGNED,
            at=NOW,
            previous={"assigned_agent_id": None},
            current={"assigned_agent_id": assignee},
        )
        scenario.mock.lock_sla.assert_not_called()
        assert [(c[0]) for c in scenario.mock.mock_calls][-6:] == [
            "lock_users",
            "assign_unassigned",
            "add_history",
            "session.flush",
            "get_public_ticket",
            "session.commit",
        ]
    assert scenario.sla.first_response_at is None and scenario.sla.response_policy_id == 10


@pytest.mark.parametrize(
    ("actor", "body", "expected"),
    [
        (1, {"agent_id": 2}, 403),
        (1, {"agent_id": 1}, 422),
        (1, {"other": 1}, 422),
        (1, None, 422),
        (4, {}, 403),
        (3, {}, 422),
        (3, {"agent_id": "1"}, 422),
        (3, {"agent_id": True}, 422),
        (3, {"agent_id": 0}, 422),
        (3, {"agent_id": 9223372036854775808}, 422),
        (3, {"agent_id": 1, "status": "OPEN"}, 422),
    ],
)
def test_assign_body_and_role(scenario, actor, body, expected):
    scenario.as_actor(actor)
    if body is None:
        response = scenario.client.post(
            BASE + "/assign", content=b"null", headers={"Content-Type": "application/json"}
        )
    else:
        response = scenario.client.post(BASE + "/assign", json=body)
    assert response.status_code == expected
    scenario.mock.assign_unassigned.assert_not_called()
    if actor == 4:
        scenario.mock.get_edit_target.assert_not_called()


@pytest.mark.parametrize(
    ("status", "assignee", "code"),
    [
        (TicketStatus.OPEN, 2, "TICKET_ALREADY_ASSIGNED"),
        (TicketStatus.CANCELED, None, "TICKET_NOT_EDITABLE"),
        (TicketStatus.IN_PROGRESS, None, "TICKET_NOT_EDITABLE"),
        (TicketStatus.OPEN, None, "SERVICE_UNAVAILABLE"),
    ],
)
def test_failed_conditional_update_reloads_state(scenario, status, assignee, code):
    scenario.as_actor(1)
    scenario.ticket.status = status
    scenario.ticket.assigned_agent_id = assignee
    scenario.mock.assign_unassigned.side_effect = None
    scenario.mock.assign_unassigned.return_value = None
    response = scenario.client.post(BASE + "/assign")
    assert response.status_code == (503 if code == "SERVICE_UNAVAILABLE" else 409)
    assert response.json()["error"]["code"] == code
    assert scenario.mock.get_edit_target.call_args.kwargs == {"lock": True}
    scenario.mock.add_history.assert_not_called()
    scenario.session.rollback.assert_called_once()


@pytest.mark.parametrize("kind", ["missing", "inactive", "wrong-role"])
@pytest.mark.parametrize("endpoint", ["assign", "reassign"])
def test_ineligible_agent_returns_conflict(scenario, kind, endpoint):
    if kind == "missing":
        del scenario.people[2]
    elif kind == "inactive":
        scenario.people[2].is_active = False
    else:
        scenario.people[2].role = UserRole.REQUESTER
    if endpoint == "reassign":
        scenario.ticket.assigned_agent_id = 1
    body = {"agent_id": 2}
    if endpoint == "reassign":
        body["reason"] = REASON
    response = scenario.client.post(BASE + "/" + endpoint, json=body)
    assert response.status_code == 409 and response.json()["error"]["code"] == "AGENT_UNAVAILABLE"
    scenario.mock.add_history.assert_not_called()


def test_reassign_locks_current_and_new_agent_and_protects_reason(scenario):
    scenario.ticket.assigned_agent_id = 1
    scenario.ticket.status = TicketStatus.WAITING_REQUESTER
    result = scenario.client.post(
        BASE + "/reassign", json={"agent_id": 2, "reason": f"　{REASON} "}
    )
    assert result.status_code == 200 and result.json()["assigned_agent"]["id"] == 2
    assert result.json()["status"] == "WAITING_REQUESTER" and REASON not in result.text
    assert scenario.ticket.assigned_at == NOW
    scenario.mock.lock_users.assert_called_once_with(scenario.session, 3, 2, 1)
    scenario.mock.add_history.assert_called_once_with(
        scenario.session,
        ticket_id=42,
        actor_id=3,
        event=HistoryEvent.TICKET_REASSIGNED,
        at=NOW,
        previous={"assigned_agent_id": 1},
        current={"assigned_agent_id": 2},
        reason=REASON,
    )
    scenario.mock.lock_sla.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"agent_id": 2},
        {"agent_id": 2, "reason": None},
        {"agent_id": 2, "reason": "　" * 15},
        {"agent_id": 2, "reason": "x" * 9},
        {"agent_id": 2, "reason": "x" * 1001},
        {"agent_id": 2, "reason": "example\0invalid"},
        {"reason": REASON},
        {"agent_id": 2, "reason": REASON, "previous_agent_id": 1},
    ],
)
def test_reassign_reason_validation(scenario, body):
    response = scenario.client.post(BASE + "/reassign", json=body)
    assert response.status_code == 422
    scenario.mock.lock_users.assert_not_called()


@pytest.mark.parametrize(
    ("assignee", "status", "code"),
    [
        (None, TicketStatus.OPEN, "TICKET_NOT_EDITABLE"),
        (1, TicketStatus.CANCELED, "TICKET_NOT_EDITABLE"),
        (2, TicketStatus.OPEN, "SAME_ASSIGNEE"),
    ],
)
def test_reassignment_uses_state_and_existing_responsibility(scenario, assignee, status, code):
    scenario.ticket.assigned_agent_id = assignee
    scenario.ticket.status = status
    response = scenario.client.post(BASE + "/reassign", json={"agent_id": 2, "reason": REASON})
    assert response.status_code == 409 and response.json()["error"]["code"] == code
    scenario.mock.add_history.assert_not_called()


def test_concurrent_reassignment_does_not_lock_new_user_out_of_order(scenario):
    from copy import copy

    scenario.ticket.assigned_agent_id = 1
    newer = copy(scenario.ticket)
    newer.assigned_agent_id = 4
    scenario.mock.get_edit_target.side_effect = [scenario.ticket, scenario.ticket, newer]
    response = scenario.client.post(BASE + "/reassign", json={"agent_id": 2, "reason": REASON})
    assert response.status_code == 503
    scenario.mock.lock_users.assert_called_once_with(scenario.session, 3, 2, 1)
    scenario.mock.update_ticket.assert_not_called()
    scenario.session.rollback.assert_called_once()


@pytest.mark.parametrize(
    ("actor", "first_met", "minutes"),
    [
        (1, None, (30, 240)),
        (3, True, (600, 4000)),
        (3, False, (30, 240)),
    ],
)
def test_priority_recalculates_only_pending_stages(scenario, actor, first_met, minutes):
    scenario.as_actor(actor)
    scenario.ticket.assigned_agent_id = 1
    sla = scenario.sla
    old_due = sla.first_response_due_at
    if first_met is not None:
        sla.first_response_at = old_due + timedelta(seconds=-1 if first_met else 1)
        sla.first_response_met = first_met
    completed_at = sla.first_response_at
    policy = scenario.mock.policy_at.return_value
    policy.first_response_minutes, policy.resolution_minutes = minutes
    response = scenario.client.patch(BASE + "/priority", json={"priority": "CRITICAL"})
    assert response.status_code == 200 and response.json()["priority"] == "CRITICAL"
    scenario.mock.policy_at.assert_called_once_with(
        scenario.session, TicketPriority.CRITICAL, OPENED
    )
    assert sla.resolution_due_at == OPENED + timedelta(minutes=minutes[1])
    assert sla.resolution_policy_id == 20 and sla.resolution_met is None
    assert sla.first_response_at == completed_at and sla.first_response_met == first_met
    if first_met is None:
        assert sla.first_response_due_at == OPENED + timedelta(minutes=minutes[0]) < NOW
        assert sla.response_policy_id == 20
    else:
        assert sla.first_response_due_at == old_due and sla.response_policy_id == 10
    assert sla.updated_at == NOW
    mock = scenario.mock
    assert [c[0] for c in mock.mock_calls][2:8] == [
        "session.execute",
        "session.execute",
        "get_user",
        "get_edit_target",
        "lock_sla",
        "operation_time",
    ]
    assert "pg_advisory_xact_lock_shared" in str(scenario.session.execute.call_args.args[0])
    mock.add_history.assert_called_once_with(
        scenario.session,
        ticket_id=42,
        actor_id=actor,
        event=HistoryEvent.PRIORITY_CHANGED,
        at=NOW,
        previous={"priority": "MEDIUM"},
        current={"priority": "CRITICAL"},
    )


@pytest.mark.parametrize(
    ("actor", "assignee", "status", "expected"),
    [
        (3, None, TicketStatus.OPEN, 200),
        (1, 1, TicketStatus.IN_PROGRESS, 200),
        (1, 2, TicketStatus.OPEN, 403),
        (4, None, TicketStatus.OPEN, 403),
        (3, 2, TicketStatus.RESOLVED, 409),
    ],
)
def test_noop_priority_still_checks_authorization_and_state(
    scenario, actor, assignee, status, expected
):
    scenario.as_actor(actor)
    scenario.ticket.assigned_agent_id = assignee
    scenario.ticket.status = status
    response = scenario.client.patch(BASE + "/priority", json={"priority": "MEDIUM"})
    assert response.status_code == expected
    assert scenario.ticket.updated_at == OPENED and scenario.sla.updated_at == OPENED
    scenario.mock.policy_at.assert_not_called()
    scenario.mock.lock_sla.assert_not_called()
    scenario.mock.add_history.assert_not_called()


@pytest.mark.parametrize("interrupt", [False, True])
def test_change_priority_without_pending_stages_does_not_require_policy(scenario, interrupt):
    sla = scenario.sla
    if interrupt:
        sla.evaluation_stopped_at = NOW
    else:
        sla.first_response_at = NOW
        sla.first_response_met = False
        sla.resolution_met = False
    response = scenario.client.patch(BASE + "/priority", json={"priority": "HIGH"})
    assert response.status_code == 200
    assert sla.updated_at == OPENED and sla.response_policy_id == sla.resolution_policy_id == 10
    scenario.mock.policy_at.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"priority": "URGENT"},
        {"priority": 12},
        {"priority": None},
        {"priority": "LOW", "status": "OPEN"},
    ],
)
def test_invalid_priority(scenario, body):
    assert scenario.client.patch(BASE + "/priority", json=body).status_code == 422
    scenario.mock.lock_sla.assert_not_called()


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("missing-sla", 503),
        ("missing-policy", 503),
        ("sla-failure", 500),
        ("history-failure", 500),
        ("commit-failure", 503),
    ],
)
def test_priority_errors_rollback_with_sanitized_response(scenario, case, status):
    if case == "missing-sla":
        scenario.mock.lock_sla.return_value = None
    elif case == "missing-policy":
        scenario.mock.policy_at.return_value = None
    elif case == "commit-failure":
        scenario.session.commit.side_effect = OperationalError(
            "private SQL", {}, Exception("driver")
        )
    else:
        failure_site = (
            scenario.session.flush if case == "sla-failure" else scenario.mock.add_history
        )
        failure_site.side_effect = IntegrityError("private SQL", {}, Exception("driver"))
    response = scenario.client.patch(BASE + "/priority", json={"priority": "LOW"})
    assert response.status_code == status and "private SQL" not in response.text
    scenario.session.rollback.assert_called_once()
    assert scenario.session.commit.call_count == (case == "commit-failure")


@pytest.mark.parametrize("endpoint", ["assign", "reassign"])
def test_assignment_history_failure_rolls_back(scenario, endpoint):
    body = {"agent_id": 2}
    if endpoint == "reassign":
        scenario.ticket.assigned_agent_id = 1
        body["reason"] = REASON
    scenario.mock.add_history.side_effect = IntegrityError("private SQL", {}, Exception("driver"))
    response = scenario.client.post(BASE + "/" + endpoint, json=body)
    assert response.status_code == 500 and "private SQL" not in response.text
    scenario.session.rollback.assert_called_once()
    scenario.session.commit.assert_not_called()


def test_revalidation_after_locks_and_precedence(scenario):
    changed = User(id=3, role=UserRole.REQUESTER, is_active=True, token_version=1)
    scenario.mock.lock_users.return_value = {3: changed}
    scenario.mock.lock_users.side_effect = None
    assert scenario.client.post(BASE + "/assign", json={"agent_id": 2}).status_code == 403
    scenario.ticket.assigned_agent_id = 1
    assert (
        scenario.client.post(BASE + "/reassign", json={"agent_id": 2, "reason": REASON}).status_code
        == 403
    )
    scenario.mock.get_user.side_effect = [scenario.people[3], None]
    assert scenario.client.patch(BASE + "/priority", json={"priority": "LOW"}).status_code == 401
    scenario.mock.get_user.side_effect = [scenario.people[3], changed]
    assert scenario.client.patch(BASE + "/priority", json={"priority": "LOW"}).status_code == 403
    scenario.mock.add_history.assert_not_called()
    assert scenario.session.rollback.call_count == 4


def test_assignment_rejects_new_profile_after_checks_and_missing_ticket_after_update(scenario):
    scenario.mock.lock_users.side_effect = None
    scenario.mock.lock_users.return_value = {
        3: User(id=3, role=UserRole.AGENT, is_active=True, token_version=1),
        2: scenario.people[2],
    }
    assert scenario.client.post(BASE + "/assign", json={"agent_id": 2}).status_code == 403
    scenario.mock.lock_users.return_value = {3: scenario.people[3], 2: scenario.people[2]}
    scenario.mock.get_edit_target.side_effect = [scenario.ticket, None]
    scenario.mock.assign_unassigned.side_effect = None
    scenario.mock.assign_unassigned.return_value = None
    assert scenario.client.post(BASE + "/assign", json={"agent_id": 2}).status_code == 404
    scenario.mock.add_history.assert_not_called()


def test_role_and_missing_target_before_body_validation(scenario):
    scenario.mock.get_edit_target.return_value = None
    for path, method in (("/assign", "POST"), ("/reassign", "POST"), ("/priority", "PATCH")):
        result = scenario.client.request(method, BASE + path, json={"wrong": 1})
        assert result.status_code == 404 and result.json()["error"]["code"] == "TICKET_NOT_FOUND"
    scenario.as_actor(2)
    assert scenario.client.post(BASE + "/reassign", json={}).status_code == 403
    scenario.mock.get_edit_target.return_value = scenario.ticket
    scenario.as_actor(3, version=2)
    assert scenario.client.post(BASE + "/assign", json={}).status_code == 401
    scenario.as_actor(3)
    scenario.people[3].is_active = False
    assert scenario.client.post(BASE + "/assign", json={}).status_code == 401
    scenario.client.headers["Authorization"] = "Bearer invalid"
    assert scenario.client.post(BASE + "/assign", json={}).status_code == 401


def test_operations_openapi(scenario):
    schema = scenario.client.get("/openapi.json").json()
    paths = schema["paths"]
    for operation, method in (("assign", "post"), ("reassign", "post"), ("priority", "patch")):
        data = paths["/api/v1/tickets/{id}/" + operation][method]
        assert data["security"] == [{"HTTPBearer": []}]
        response = data["responses"]
        assert set(response) == {
            "200",
            "400",
            "401",
            "403",
            "404",
            "409",
            "413",
            "415",
            "422",
            "500",
            "503",
        }
        assert "WWW-Authenticate" in response["401"]["headers"]
        assert {"Cache-Control", "X-Request-ID"} <= set(response["200"]["headers"])
        assert response["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
            "/TicketResponse"
        )
        body = data["requestBody"]
        if operation == "assign":
            assert not body["required"]
            options = body["content"]["application/json"]["schema"]["oneOf"]
            assert options[0]["additionalProperties"] is False
            assert options[1]["required"] == ["agent_id"]
        else:
            assert body["required"]
    components = schema["components"]["schemas"]
    assert set(components["ReassignAgent"]["required"]) == {"agent_id", "reason"}
    assert components["ReassignAgent"]["properties"]["reason"]["minLength"] == 10
    assert components["ReassignAgent"]["properties"]["reason"]["maxLength"] == 1000
    assert components["ChangePriority"]["required"] == ["priority"]
    assert components["TicketPriority"]["enum"] == ["LOW", "MEDIUM", "HIGH", "CRITICAL"]


@pytest.mark.parametrize("own", [True, False])
def test_conditional_assignment_sql_and_sla_lock(own):
    session = Mock(spec=Session)
    session.execute.return_value.scalar_one_or_none.return_value = NOW
    assert tickets.assign_unassigned(session, 42, 2, self_assignment=own) == NOW
    compiled = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "tickets.assigned_agent_id IS NULL" in sql and "tickets.id =" in sql
    assert "tickets.status IN" in sql and "RETURNING tickets.assigned_at" in sql
    assert sql.count("greatest(statement_timestamp(), tickets.updated_at)") == 2
    assert compiled.params["status_1"] == (
        [TicketStatus.OPEN]
        if own
        else [TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING_REQUESTER]
    )
    ticket_events.lock_sla(session, 42)
    lock = session.scalar.call_args.args[0]
    assert str(lock).endswith("FOR UPDATE") and lock.get_execution_options()["populate_existing"]


def test_reason_stays_outside_assignee_change_objects():
    session = Mock(spec=Session)
    ticket_events.add_history(
        session,
        ticket_id=42,
        actor_id=3,
        event=HistoryEvent.TICKET_REASSIGNED,
        at=NOW,
        previous={"assigned_agent_id": 1},
        current={"assigned_agent_id": 2},
        reason=REASON,
    )
    event = session.add.call_args.args[0]
    assert event.reason == REASON
    assert event.previous_values == {"assigned_agent_id": 1}
    assert event.new_values == {"assigned_agent_id": 2}
