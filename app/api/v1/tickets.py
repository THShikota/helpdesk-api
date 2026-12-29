from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from app.api.dependencies import (
    AppSettings,
    RequestSession,
    reject_body,
    reject_query,
    validate_list_request,
    validate_write_request,
)
from app.api.responses import BEARER_CHALLENGE_HEADER, RESPONSE_HEADERS, documented_error
from app.api.v1.auth import AuthenticatedIdentity, TokenIdentity
from app.schemas.common import MAX_BIGINT_ID, DecimalInput
from app.schemas.tickets import (
    TicketCreate,
    TicketFilters,
    TicketPatch,
    TicketResponse,
    TicketsPage,
)
from app.services import tickets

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
