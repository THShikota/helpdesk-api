from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter, ValidationError

from app.api.dependencies import (
    AppSettings,
    RequestSession,
    invalid_request,
    reject_body,
    reject_query,
    validate_list_request,
    validate_write_request,
)
from app.api.responses import BEARER_CHALLENGE_HEADER, RESPONSE_HEADERS, documented_error
from app.api.v1.auth import Administrator, AuthenticatedIdentity, TokenIdentity
from app.domain.enums import UserRole
from app.domain.ticket_transitions import TransitionFieldsError
from app.domain.tickets import (
    TicketError,
    TicketFailure,
    require_responsible_or_admin,
    require_support,
)
from app.models.tickets import Ticket
from app.schemas.auth import MeResponse
from app.schemas.common import MAX_BIGINT_ID, DecimalInput
from app.schemas.tickets import (
    AssignAgent,
    AssignSelf,
    ChangePriority,
    ReassignAgent,
    StatusInput,
    TicketCreate,
    TicketFilters,
    TicketPatch,
    TicketResponse,
    TicketsPage,
    TicketTransition,
)
from app.services import ticket_operations, ticket_transitions, tickets

_OK = {"headers": RESPONSE_HEADERS}
router = APIRouter(
    prefix="/tickets",
    tags=["Chamados"],
    responses={
        400: documented_error("BAD_REQUEST"),
        401: {
            **documented_error(
                "AUTHENTICATION_REQUIRED, INVALID_TOKEN, TOKEN_EXPIRED ou TOKEN_REVOKED"
            ),
            "headers": {**RESPONSE_HEADERS, **BEARER_CHALLENGE_HEADER},
        },
        413: documented_error("PAYLOAD_TOO_LARGE"),
        415: documented_error("UNSUPPORTED_MEDIA_TYPE"),
        422: documented_error("VALIDATION_ERROR"),
        500: documented_error("INTERNAL_SERVER_ERROR"),
        503: documented_error("SERVICE_UNAVAILABLE"),
    },
)
TicketId = Annotated[DecimalInput, Path(ge=1, le=MAX_BIGINT_ID)]


def editable_target(identity: AuthenticatedIdentity, id: TicketId, session: RequestSession) -> int:
    tickets.edit_target(session, id, identity.id, identity.role)
    return id


EditableTarget = Annotated[int, Depends(editable_target)]


def support_identity(identity: AuthenticatedIdentity) -> MeResponse:
    require_support(identity.role)
    return identity


SupportIdentity = Annotated[MeResponse, Depends(support_identity)]


def support_target(identity: SupportIdentity, id: TicketId, session: RequestSession) -> Ticket:
    return tickets.visible_ticket(session, id, identity.id, identity.role)


SupportTarget = Annotated[Ticket, Depends(support_target)]


def admin_target(actor: Administrator, id: TicketId, session: RequestSession) -> int:
    tickets.visible_ticket(session, id, actor.user_id, UserRole.ADMIN)
    return id


AdminTarget = Annotated[int, Depends(admin_target)]


def priority_target(identity: SupportIdentity, ticket: SupportTarget) -> int:
    require_responsible_or_admin(identity.role, identity.id, ticket.assigned_agent_id)
    return ticket.id


PriorityTarget = Annotated[int, Depends(priority_target)]


def assignment_id(request: Request, identity: MeResponse) -> int | None:
    validate_write_request(request)
    body = getattr(request.state, "json_body", {})
    try:
        if identity.role == UserRole.ADMIN:
            return AssignAgent.model_validate(body).agent_id
        if isinstance(body, dict) and "agent_id" in body:
            target = AssignAgent.model_validate({"agent_id": body["agent_id"]}).agent_id
            if target != identity.id:
                raise TicketError(TicketFailure.FORBIDDEN)
        AssignSelf.model_validate(body)
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in exc.errors(include_input=False, include_context=False)
            ]
        ) from None
    return None


@router.post(
    "",
    status_code=201,
    summary="Abrir chamado",
    responses={
        201: {
            "description": "Chamado aberto",
            "headers": {
                **RESPONSE_HEADERS,
                "Location": {"schema": {"type": "string"}, "example": "/api/v1/tickets/42"},
            },
        },
        404: documented_error("CATEGORY_NOT_FOUND"),
        409: documented_error("CATEGORY_INACTIVE"),
    },
)
def create_ticket(
    request: Request,
    response: Response,
    _identity: AuthenticatedIdentity,
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
    data: TicketCreate,
) -> TicketResponse:
    validate_write_request(request)
    ticket = tickets.open_ticket(session, settings, claims, data)
    response.headers["Location"] = f"{settings.api_prefix}/tickets/{ticket.id}"
    return ticket


@router.get("", summary="Listar chamados visíveis", responses={200: _OK})
def list_tickets(
    request: Request,
    identity: AuthenticatedIdentity,
    session: RequestSession,
    filters: Annotated[TicketFilters, Query()],
) -> TicketsPage:
    validate_list_request(request)
    return tickets.list_tickets(session, filters, identity.id, identity.role)


@router.get(
    "/{id}",
    summary="Consultar chamado",
    responses={200: _OK, 404: documented_error("TICKET_NOT_FOUND")},
)
def get_ticket(
    request: Request, identity: AuthenticatedIdentity, session: RequestSession, id: TicketId
) -> TicketResponse:
    ticket = tickets.get_ticket(session, id, identity.id, identity.role)
    reject_query(request)
    reject_body(request)
    return ticket


@router.patch(
    "/{id}",
    summary="Editar chamado",
    responses={
        200: _OK,
        403: documented_error("FORBIDDEN"),
        404: documented_error("TICKET_NOT_FOUND ou CATEGORY_NOT_FOUND"),
        409: documented_error("TICKET_NOT_EDITABLE ou CATEGORY_INACTIVE"),
    },
)
def update_ticket(
    request: Request,
    target: EditableTarget,
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
    data: TicketPatch,
) -> TicketResponse:
    validate_write_request(request)
    return tickets.update_ticket(session, settings, claims, target, data)


_FORBIDDEN = documented_error("FORBIDDEN")
_TICKET_NOT_FOUND = documented_error("TICKET_NOT_FOUND")


@router.post(
    "/{id}/assign",
    summary="Assumir ou atribuir chamado",
    description="Agent usa corpo vazio ou {}. Admin deve informar agent_id.",
    responses={
        200: _OK,
        403: _FORBIDDEN,
        404: _TICKET_NOT_FOUND,
        409: documented_error("AGENT_UNAVAILABLE, TICKET_ALREADY_ASSIGNED ou TICKET_NOT_EDITABLE"),
    },
    openapi_extra={
        "requestBody": {
            "required": False,
            "content": {
                "application/json": {
                    "schema": {
                        "oneOf": [AssignSelf.model_json_schema(), AssignAgent.model_json_schema()]
                    }
                }
            },
        },
    },
)
def assign_ticket(
    request: Request,
    identity: SupportIdentity,
    ticket: SupportTarget,
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
) -> TicketResponse:
    return ticket_operations.assign_ticket(
        session, settings, claims, ticket.id, assignment_id(request, identity)
    )


@router.post(
    "/{id}/reassign",
    summary="Reatribuir chamado",
    responses={
        200: _OK,
        403: _FORBIDDEN,
        404: _TICKET_NOT_FOUND,
        409: documented_error("AGENT_UNAVAILABLE, TICKET_NOT_EDITABLE ou SAME_ASSIGNEE"),
    },
)
def reassign_ticket(
    request: Request,
    target: AdminTarget,
    claims: Administrator,
    session: RequestSession,
    settings: AppSettings,
    data: ReassignAgent,
) -> TicketResponse:
    validate_write_request(request)
    return ticket_operations.reassign_ticket(session, settings, claims, target, data)


@router.patch(
    "/{id}/priority",
    summary="Alterar prioridade de chamado",
    responses={
        200: _OK,
        403: _FORBIDDEN,
        404: _TICKET_NOT_FOUND,
        409: documented_error("TICKET_NOT_EDITABLE"),
    },
)
def change_priority(
    request: Request,
    target: PriorityTarget,
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
    data: ChangePriority,
) -> TicketResponse:
    validate_write_request(request)
    return ticket_operations.change_priority(session, settings, claims, target, data.priority)


_status_input = TypeAdapter(StatusInput, config={"strict": True})


def transition_target(
    request: Request, identity: AuthenticatedIdentity, id: TicketId, session: RequestSession
) -> int:
    ticket = tickets.visible_ticket(session, id, identity.id, identity.role)
    body = getattr(request.state, "json_body", None)
    if isinstance(body, dict):
        try:
            target = _status_input.validate_python(body.get("target_status"))
        except ValidationError:
            # O schema da rota trata um discriminador ausente ou inválido.
            return id
        ticket_transitions.authorize_transition(ticket, identity.id, identity.role, target)
    return id


TransitionTarget = Annotated[int, Depends(transition_target)]


@router.post(
    "/{id}/transitions",
    summary="Aplicar transição de status",
    description=(
        "A autorização depende do estado atual, do perfil e do vínculo com o chamado. "
        "Resolução exige solução. Cancelamento e reabertura exigem justificativa. "
        "Somente Admin informa novo analista na reabertura com responsável inelegível."
    ),
    responses={
        200: _OK,
        403: _FORBIDDEN,
        404: _TICKET_NOT_FOUND,
        409: documented_error("INVALID_STATUS_TRANSITION ou AGENT_UNAVAILABLE"),
    },
)
def transition_ticket(
    request: Request,
    target: TransitionTarget,
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
    data: TicketTransition,
) -> TicketResponse:
    validate_write_request(request)
    try:
        return ticket_transitions.transition_ticket(session, settings, claims, target, data)
    except TransitionFieldsError:
        raise invalid_request("body") from None
