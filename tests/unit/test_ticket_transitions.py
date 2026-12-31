from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from itertools import product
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
from app.domain.enums import (
    HistoryEvent,
    HistoryVisibility,
    InteractionOrigin,
    InteractionType,
    TicketPriority,
    UserRole,
)
from app.domain.enums import TicketStatus as State
from app.main import create_app
from app.models import Ticket, TicketSLA, User
from app.repositories import ticket_events, tickets, users

BASE = "/api/v1/tickets/42/transitions"
OPENED = datetime(2026, 12, 29, 12, tzinfo=UTC)
NOW = OPENED + timedelta(hours=1)
REASON = "Falha novamente observada no equipamento."
SOLUTION = "Restabelecimento confirmado."

ALLOWED = {
    (State.OPEN, State.IN_PROGRESS),
    (State.OPEN, State.CANCELED),
    (State.IN_PROGRESS, State.WAITING_REQUESTER),
    (State.IN_PROGRESS, State.RESOLVED),
    (State.IN_PROGRESS, State.CANCELED),
    (State.WAITING_REQUESTER, State.IN_PROGRESS),
    (State.WAITING_REQUESTER, State.CANCELED),
    (State.RESOLVED, State.IN_PROGRESS),
    (State.RESOLVED, State.CLOSED),
}


@pytest.fixture
def scenario(monkeypatch):
    key = SecretStr(urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))
    settings = Settings(
        environment="test",
        jwt_secret=key,
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="transitions",
    )
    tokens = AccessTokens(settings, clock=lambda: NOW)
    people = {
        i: User(
            id=i,
            email=f"person{i}@example.com",
            name=f"Pessoa {i}",
            role=role,
            is_active=True,
            token_version=1,
        )
        for i, role in enumerate(
            [UserRole.REQUESTER, UserRole.AGENT, UserRole.ADMIN, UserRole.AGENT], 1
        )
    }
    ticket = Ticket(
        id=42,
        title="Rede indisponível",
        description="Equipamento sem acesso.",
        priority=TicketPriority.HIGH,
        requester_id=1,
        category_id=9,
        created_at=OPENED,
        updated_at=OPENED,
        assigned_agent_id=2,
        assigned_at=OPENED,
    )
    sla = TicketSLA(
        ticket_id=42,
        response_policy_id=10,
        resolution_policy_id=11,
        first_response_due_at=NOW,
        resolution_due_at=NOW,
        created_at=OPENED,
        updated_at=OPENED,
    )
    session = Mock(spec=Session)
    repo = Mock()
    repo.attach_mock(session, "session")
    repo.get_user.side_effect = lambda _, i, **kwargs: people.get(i)
    repo.lock_users.side_effect = lambda _, *ids: {i: people[i] for i in ids if i in people}
    repo.lock_sla.return_value = sla
    repo.operation_time.return_value = NOW

    def use_state(state):
        ticket.status = state
        ticket.started_at = None if state == State.OPEN else OPENED
        resolved = state in (State.RESOLVED, State.CLOSED)
        ticket.resolved_at = OPENED + timedelta(minutes=25) if resolved else None
        ticket.resolution_description = SOLUTION if resolved else None
        sla.resolution_met = True if resolved else None
        ticket.closed_at = NOW if state == State.CLOSED else None
        ticket.canceled_at = NOW if state == State.CANCELED else None

    def find(_, id, actor, role, *, lock):
        if id != ticket.id or (role == UserRole.REQUESTER and ticket.requester_id != actor):
            return None
        return ticket

    def update(_, id, changes, at):
        for name, value in changes.items():
            setattr(ticket, name, value)
        ticket.updated_at = at

    def public(_, id, actor, role):
        fields = (
            "id",
            "title",
            "description",
            "priority",
            "status",
            "created_at",
            "updated_at",
            "resolved_at",
            "resolution_description",
            "canceled_at",
            "closed_at",
        )
        return {
            **{name: getattr(ticket, name) for name in fields},
            "requester": {"id": ticket.requester_id, "name": "Solicitante"},
            "category": {"id": 9, "name": "Rede"},
            "assigned_agent": {"id": ticket.assigned_agent_id, "name": "Analista"}
            if ticket.assigned_agent_id is not None
            else None,
        }

    repo.get_edit_target.side_effect = find
    repo.update_ticket.side_effect = update
    repo.get_public_ticket.side_effect = public
    use_state(State.IN_PROGRESS)
    for module, names in (
        (users, ("get_user", "lock_users")),
        (tickets, ("get_edit_target", "update_ticket", "get_public_ticket")),
        (ticket_events, ("lock_sla", "operation_time", "add_resolution_comment", "add_history")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, getattr(repo, name))
    app = create_app(settings)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[_tokens] = lambda: tokens
    with TestClient(app, raise_server_exceptions=False) as client:

        def login(id, *, version=1, issued=NOW):
            token = AccessTokens(settings, clock=lambda: issued).issue(id, version)
            client.headers["Authorization"] = f"Bearer {token}"

        login(3)
        yield SimpleNamespace(
            client=client,
            login=login,
            use_state=use_state,
            repo=repo,
            session=session,
            ticket=ticket,
            sla=sla,
            people=people,
        )


def payload(source, target):
    body = {"target_status": target}
    if target == State.RESOLVED:
        body["resolution_description"] = SOLUTION
    if target == State.CANCELED or (source, target) == (State.RESOLVED, State.IN_PROGRESS):
        body["reason"] = REASON
    return body


@pytest.mark.parametrize(("source", "target"), list(product(State, repeat=2)))
def test_matrix_all_36_combinations(scenario, source, target):
    scenario.use_state(source)
    response = scenario.client.post(BASE, json=payload(source, target))
    if (source, target) in ALLOWED:
        assert response.status_code == 200
        assert response.json()["status"] == target
        scenario.session.commit.assert_called_once()
        scenario.repo.add_history.assert_called_once()
    else:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"
        assert scenario.ticket.status == source
        scenario.repo.update_ticket.assert_not_called()
        scenario.repo.add_history.assert_not_called()


@pytest.mark.parametrize(
    ("actor", "requester", "source", "target", "assignee", "status"),
    [
        (1, 3, State.OPEN, State.CANCELED, None, 404),
        (1, 1, State.OPEN, State.IN_PROGRESS, 2, 403),
        (1, 1, State.OPEN, State.CANCELED, None, 200),
        (1, 1, State.OPEN, State.CANCELED, 2, 403),
        (4, 4, State.OPEN, State.CANCELED, None, 200),
        (4, 1, State.IN_PROGRESS, State.RESOLVED, 2, 403),
        (2, 1, State.IN_PROGRESS, State.RESOLVED, 2, 200),
        (2, 1, State.IN_PROGRESS, State.CANCELED, 2, 403),
        (1, 1, State.RESOLVED, State.IN_PROGRESS, 2, 200),
        (4, 4, State.RESOLVED, State.IN_PROGRESS, 2, 200),
        (2, 1, State.RESOLVED, State.IN_PROGRESS, 2, 200),
        (2, 1, State.RESOLVED, State.CLOSED, 2, 403),
        (4, 4, State.RESOLVED, State.CLOSED, 2, 200),
        (1, 1, State.RESOLVED, State.CLOSED, 2, 200),
    ],
)
def test_transition_roles_and_owner_rights(
    scenario, actor, requester, source, target, assignee, status
):
    scenario.use_state(source)
    scenario.login(actor)
    scenario.ticket.requester_id = requester
    scenario.ticket.assigned_agent_id = assignee
    response = scenario.client.post(BASE, json=payload(source, target))
    assert response.status_code == status
    if status != 200:
        scenario.repo.add_history.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "code"),
    [
        ("missing", "AUTHENTICATION_REQUIRED"),
        ("invalid", "INVALID_TOKEN"),
        ("revoked", "TOKEN_REVOKED"),
        ("inactive", "TOKEN_REVOKED"),
        ("expired", "TOKEN_EXPIRED"),
    ],
)
def test_transition_authentication(scenario, kind, code):
    if kind == "missing":
        del scenario.client.headers["Authorization"]
    elif kind == "invalid":
        scenario.client.headers["Authorization"] = "Bearer broken"
    elif kind == "revoked":
        scenario.login(3, version=2)
    elif kind == "inactive":
        scenario.people[3].is_active = False
    else:
        scenario.login(3, issued=NOW - timedelta(days=1))
    response = scenario.client.post(BASE, json={})
    assert response.status_code == 401 and response.json()["error"]["code"] == code
    assert response.headers["WWW-Authenticate"] == "Bearer"
    scenario.repo.get_edit_target.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"target_status": "PENDING"},
        {"target_status": None},
        {"target_status": 2},
        {"target_status": "RESOLVED"},
        {"target_status": "RESOLVED", "resolution_description": None},
        {"target_status": "RESOLVED", "resolution_description": "x" * 9},
        {"target_status": "RESOLVED", "resolution_description": "x" * 5001},
        {"target_status": "RESOLVED", "resolution_description": "　" * 10},
        {"target_status": "RESOLVED", "resolution_description": SOLUTION, "origin": "RESOLUTION"},
        {"target_status": "RESOLVED", "resolution_description": SOLUTION, "reason": REASON},
        {"target_status": "WAITING_REQUESTER", "reason": REASON},
        {"target_status": "WAITING_REQUESTER", "resolution_description": SOLUTION},
        {"target_status": "WAITING_REQUESTER", "agent_id": 2},
        {"target_status": "CANCELED"},
        {"target_status": "CANCELED", "reason": None},
        {"target_status": "CANCELED", "reason": "x" * 9},
        {"target_status": "CANCELED", "reason": "x" * 1001},
        {"target_status": "CANCELED", "reason": " \u200a" * 10},
        {"target_status": "CANCELED", "reason": REASON, "actor_id": 4},
        {"target_status": "CANCELED", "reason": REASON, "agent_id": None},
    ],
)
def test_invalid_transition_fields(scenario, body):
    assert scenario.client.post(BASE, json=body).status_code == 422
    scenario.repo.update_ticket.assert_not_called()
    scenario.repo.add_history.assert_not_called()


@pytest.mark.parametrize("length", [10, 3000, 3001, 5000])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_resolution_sends_full_text_and_inclusive_sla(scenario, length, offset):
    solution = "á" * length
    moment = NOW + timedelta(microseconds=offset)
    scenario.repo.operation_time.return_value = moment
    response = scenario.client.post(
        BASE,
        json={"target_status": "RESOLVED", "resolution_description": solution},
    )
    assert response.status_code == 200 and response.json()["resolution_description"] == solution
    scenario.repo.add_resolution_comment.assert_called_once_with(
        scenario.session, 42, 3, solution, moment
    )
    assert scenario.ticket.resolved_at == scenario.sla.first_response_at == moment
    assert scenario.sla.resolution_met is (offset <= 0)
    assert scenario.sla.first_response_met is (offset <= 0)
    assert scenario.sla.resolution_policy_id == 11 and scenario.sla.response_policy_id == 10
    events = scenario.repo.add_history.call_args_list
    assert len(events) == 1 and events[0].kwargs["event"] == HistoryEvent.TICKET_RESOLVED
    assert events[0].kwargs["current"]["resolution_description"] == solution


@pytest.mark.parametrize("actor", [2, 3])
def test_resolution_by_requester_does_not_end_first_response(scenario, actor):
    scenario.ticket.requester_id = actor
    scenario.login(actor)
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 200
    )
    assert scenario.sla.first_response_at is scenario.sla.first_response_met is None
    assert scenario.sla.evaluation_stopped_at is None
    assert scenario.sla.resolution_met is True
    assert scenario.client.post(BASE, json={"target_status": "CLOSED"}).status_code == 200
    assert scenario.sla.first_response_at is scenario.sla.first_response_met is None
    assert scenario.sla.evaluation_stopped_at is None
    scenario.repo.add_resolution_comment.assert_called_once()


def test_reopening_keeps_prior_reply_and_reevaluates_new_resolution(scenario):
    before = OPENED + timedelta(minutes=1)
    scenario.sla.first_response_at = before
    scenario.sla.first_response_met = True
    scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED))
    assert scenario.sla.resolution_met is True
    scenario.repo.operation_time.return_value = NOW + timedelta(seconds=1)
    opened = scenario.client.post(BASE, json=payload(State.RESOLVED, State.IN_PROGRESS))
    assert opened.status_code == 200 and opened.json()["resolved_at"] is None
    assert opened.json()["resolution_description"] is None
    assert scenario.ticket.started_at == OPENED and scenario.ticket.created_at == OPENED
    assert scenario.sla.resolution_met is None and scenario.sla.resolution_due_at == NOW
    history = scenario.repo.add_history.call_args.kwargs
    assert history["event"] == HistoryEvent.TICKET_REOPENED and history["reason"] == REASON
    assert history["previous"] == {
        "status": "RESOLVED",
        "resolved_at": "2026-12-29T13:00:00Z",
        "resolution_description": SOLUTION,
        "resolution_due_at": "2026-12-29T13:00:00Z",
        "resolution_policy_id": 11,
        "resolution_met": True,
    }
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 200
    )
    assert (
        scenario.sla.resolution_met is False
        and scenario.repo.add_resolution_comment.call_count == 2
    )
    assert scenario.sla.first_response_at == before and scenario.sla.first_response_met is True


@pytest.mark.parametrize(
    ("role", "active", "next_id", "status", "code"),
    [
        (UserRole.AGENT, True, 4, 422, "VALIDATION_ERROR"),
        (UserRole.AGENT, False, None, 422, "VALIDATION_ERROR"),
        (UserRole.AGENT, False, 2, 409, "AGENT_UNAVAILABLE"),
        (UserRole.REQUESTER, True, 1, 409, "AGENT_UNAVAILABLE"),
        (UserRole.REQUESTER, True, 99, 409, "AGENT_UNAVAILABLE"),
        (UserRole.REQUESTER, True, 4, 200, None),
        (UserRole.AGENT, False, 4, 200, None),
    ],
)
def test_reopen_with_eligibility_and_private_reassignment(
    scenario, role, active, next_id, status, code
):
    scenario.use_state(State.RESOLVED)
    scenario.people[2].role, scenario.people[2].is_active = role, active
    body = payload(State.RESOLVED, State.IN_PROGRESS)
    if next_id is not None:
        body["agent_id"] = next_id
    response = scenario.client.post(BASE, json=body)
    assert response.status_code == status
    if status == 200:
        assert scenario.ticket.assigned_agent_id == next_id and scenario.ticket.assigned_at == NOW
        private, public = [record.kwargs for record in scenario.repo.add_history.call_args_list]
        assert private["event"] == HistoryEvent.TICKET_REASSIGNED and private["reason"] == REASON
        assert private["visibility"] == HistoryVisibility.INTERNAL
        assert public["event"] == HistoryEvent.TICKET_REOPENED and public["reason"] is None
        assert REASON not in response.text
        scenario.repo.lock_users.assert_called_once_with(scenario.session, 2, 3, 4)
    else:
        assert response.json()["error"]["code"] == code
        scenario.repo.update_ticket.assert_not_called()
        scenario.repo.add_history.assert_not_called()


def test_ineligible_agent_blocks_start_and_reopen_by_owner(scenario):
    scenario.people[2].is_active = False
    scenario.use_state(State.OPEN)
    start = scenario.client.post(BASE, json={"target_status": "IN_PROGRESS"})
    assert start.status_code == 409 and start.json()["error"]["code"] == "AGENT_UNAVAILABLE"
    scenario.use_state(State.RESOLVED)
    scenario.login(1)
    reopen = scenario.client.post(BASE, json=payload(State.RESOLVED, State.IN_PROGRESS))
    assert reopen.status_code == 409 and reopen.json()["error"]["code"] == "AGENT_UNAVAILABLE"
    scenario.repo.add_history.assert_not_called()


@pytest.mark.parametrize(
    "agent_condition",
    ["inactive_agent", "non_agent_role", "missing_agent"],
)
def test_resume_rejects_missing_or_ineligible_agent_without_side_effects(scenario, agent_condition):
    scenario.login(3)
    scenario.use_state(State.WAITING_REQUESTER)
    scenario.ticket.updated_at = OPENED + timedelta(minutes=35)
    scenario.sla.first_response_at = OPENED + timedelta(minutes=10)
    scenario.sla.first_response_met = True
    if agent_condition == "missing_agent":
        # Simulate an inconsistent row that the database constraint normally rejects.
        scenario.ticket.assigned_agent_id = None
        scenario.ticket.assigned_at = None
    elif agent_condition == "inactive_agent":
        scenario.people[2].is_active = False
    else:
        scenario.people[2].role = UserRole.REQUESTER

    ticket_before = {
        column.key: getattr(scenario.ticket, column.key) for column in Ticket.__table__.columns
    }
    sla_before = {
        column.key: getattr(scenario.sla, column.key) for column in TicketSLA.__table__.columns
    }
    request_id = "550e8400-e29b-41d4-a716-446655440000"
    response = scenario.client.post(
        BASE, json={"target_status": "IN_PROGRESS"}, headers={"X-Request-ID": request_id}
    )

    assert response.status_code == 409
    assert response.headers["X-Request-ID"] == request_id
    assert response.json() == {
        "error": {
            "code": "AGENT_UNAVAILABLE",
            "message": "O analista indicado está indisponível.",
            "request_id": request_id,
        }
    }
    assert {field: getattr(scenario.ticket, field) for field in ticket_before} == ticket_before
    assert {field: getattr(scenario.sla, field) for field in sla_before} == sla_before
    scenario.repo.lock_sla.assert_not_called()
    scenario.repo.update_ticket.assert_not_called()
    scenario.repo.add_history.assert_not_called()
    scenario.repo.add_resolution_comment.assert_not_called()
    scenario.session.flush.assert_not_called()
    scenario.session.commit.assert_not_called()


@pytest.mark.parametrize(("answered", "delta"), [(False, 0), (False, 1), (True, 1)])
def test_cancellation_records_internal_flags_and_preserves_existing_results(
    scenario, answered, delta
):
    response_at = OPENED if answered else None
    scenario.sla.first_response_at = response_at
    scenario.sla.first_response_met = True if answered else None
    moment = NOW + timedelta(microseconds=delta)
    scenario.repo.operation_time.return_value = moment
    result = scenario.client.post(
        BASE, json={"target_status": "CANCELED", "reason": "　" + "x" * 1000 + " "}
    )
    assert result.status_code == 200
    assert scenario.ticket.canceled_at == scenario.sla.evaluation_stopped_at == moment
    assert scenario.sla.first_response_at == response_at and scenario.sla.resolution_met is None
    last = scenario.repo.add_history.call_args.kwargs
    assert last["event"] == HistoryEvent.TICKET_CANCELED and last["reason"] == "x" * 1000
    assert last["current"]["first_response_pending_overdue"] is (None if answered else delta > 0)
    assert last["current"]["resolution_pending_overdue"] is (delta > 0)
    assert "overdue" not in result.text


def test_start_wait_resume_and_close_keep_expected_times(scenario):
    scenario.use_state(State.OPEN)
    assert scenario.client.post(BASE, json={"target_status": "IN_PROGRESS"}).status_code == 200
    assert scenario.ticket.started_at == NOW
    assert scenario.sla.first_response_at is None
    scenario.repo.operation_time.return_value = NOW + timedelta(minutes=10)
    for state in (State.WAITING_REQUESTER, State.IN_PROGRESS, State.RESOLVED, State.CLOSED):
        assert (
            scenario.client.post(BASE, json=payload(scenario.ticket.status, state)).status_code
            == 200
        )
        assert scenario.ticket.started_at == NOW
        assert scenario.sla.first_response_due_at == scenario.sla.resolution_due_at == NOW
    assert scenario.ticket.closed_at == scenario.ticket.resolved_at == NOW + timedelta(minutes=10)
    scenario.repo.add_resolution_comment.assert_called_once()


@pytest.mark.parametrize("stage", ["ticket", "comment", "sla", "history", "commit", "connection"])
def test_failures_are_sanitized_and_rollback(scenario, stage):
    fail = IntegrityError("private SQL", {}, Exception("private database detail"))
    if stage == "commit":
        scenario.session.commit.side_effect = fail
    elif stage == "connection":
        scenario.session.commit.side_effect = OperationalError(
            "private SQL", {}, Exception("private database detail")
        )
    elif stage == "sla":
        scenario.session.flush.side_effect = fail
    else:
        site = {
            "ticket": "update_ticket",
            "comment": "add_resolution_comment",
            "history": "add_history",
        }[stage]
        getattr(scenario.repo, site).side_effect = fail
    result = scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED))
    assert result.status_code == (503 if stage == "connection" else 500)
    assert "private" not in result.text
    assert scenario.session.commit.call_count == (stage in ("commit", "connection"))
    scenario.session.rollback.assert_called_once()


def test_locks_reload_state_and_actor_before_sla(scenario):
    from copy import copy

    original = scenario.ticket
    changed = copy(original)
    changed.assigned_agent_id = 4
    scenario.repo.get_edit_target.side_effect = [original, original, changed]
    result = scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED))
    assert result.status_code == 503
    scenario.repo.lock_users.assert_called_once_with(scenario.session, 2, 3)
    scenario.repo.lock_sla.assert_not_called()
    scenario.session.rollback.assert_called_once()
    changed.assigned_agent_id = 2
    changed.status = State.RESOLVED
    scenario.repo.get_edit_target.side_effect = [original, original, changed]
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 409
    )
    scenario.repo.get_edit_target.side_effect = [original, original, original]
    scenario.repo.lock_users.side_effect = lambda *_: {2: scenario.people[2]}
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 401
    )
    scenario.repo.get_edit_target.side_effect = [original, original, original]
    scenario.repo.lock_users.side_effect = lambda *_: {
        2: scenario.people[2],
        3: User(id=3, role=UserRole.AGENT, is_active=True, token_version=1),
    }
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 403
    )
    scenario.repo.add_history.assert_not_called()


def test_sla_missing_or_bad_snapshot_fails_closed(scenario):
    scenario.repo.lock_sla.return_value = None
    assert (
        scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED)).status_code
        == 503
    )
    scenario.repo.lock_sla.return_value = scenario.sla
    scenario.use_state(State.RESOLVED)
    scenario.ticket.resolved_at = None
    assert (
        scenario.client.post(BASE, json=payload(State.RESOLVED, State.IN_PROGRESS)).status_code
        == 503
    )
    scenario.repo.add_history.assert_not_called()


def test_reopen_never_adds_a_user_lock_after_the_ticket_lock(scenario):
    from copy import copy

    scenario.use_state(State.RESOLVED)
    scenario.people[2].is_active = False
    stale = copy(scenario.ticket)
    stale.status = State.IN_PROGRESS
    scenario.repo.get_edit_target.side_effect = [scenario.ticket, stale, scenario.ticket]
    result = scenario.client.post(
        BASE,
        json={"target_status": "IN_PROGRESS", "reason": REASON, "agent_id": 4},
    )
    assert result.status_code == 503
    scenario.repo.lock_users.assert_called_once_with(scenario.session, 2, 3)
    scenario.repo.add_history.assert_not_called()
    scenario.session.rollback.assert_called_once()


def test_resolution_persistence_and_openapi(scenario):
    scenario.client.post(BASE, json=payload(State.IN_PROGRESS, State.RESOLVED))
    calls = [entry[0] for entry in scenario.repo.mock_calls]
    assert calls[-8:] == [
        "lock_sla",
        "operation_time",
        "add_resolution_comment",
        "update_ticket",
        "add_history",
        "session.flush",
        "get_public_ticket",
        "session.commit",
    ]
    schema = scenario.client.get("/openapi.json").json()
    operation = schema["paths"]["/api/v1/tickets/{id}/transitions"]["post"]
    assert operation["security"] == [{"HTTPBearer": []}]
    statuses = operation["responses"]
    assert set(statuses) == {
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
    assert "WWW-Authenticate" in statuses["401"]["headers"]
    assert {"Cache-Control", "X-Request-ID"} <= set(statuses["200"]["headers"])
    assert statuses["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/TicketResponse"
    )
    components = schema["components"]["schemas"]
    fields = components["TransitionFields"]
    assert fields["required"] == ["target_status"] and not fields["additionalProperties"]
    assert fields["properties"]["resolution_description"]["maxLength"] == 5000
    assert fields["properties"]["reason"]["minLength"] == 10
    assert len(components["TicketTransition"]["allOf"]) == 4
    assert (
        scenario.client.post(
            BASE,
            content='{"target_status":"CLOSED","target_status":"CLOSED"}',
            headers={"Content-Type": "application/json"},
        ).status_code
        == 422
    )


def test_repository_creates_public_resolution_interaction_with_controlled_origin():
    session = Mock(spec=Session)
    ticket_events.add_resolution_comment(session, 42, 3, SOLUTION, NOW)
    row = session.add.call_args.args[0]
    assert (
        row.interaction_type == InteractionType.PUBLIC_COMMENT
        and row.origin == InteractionOrigin.RESOLUTION
    )
    assert (row.ticket_id, row.author_id, row.content, row.created_at) == (42, 3, SOLUTION, NOW)
    session.commit.assert_not_called()
