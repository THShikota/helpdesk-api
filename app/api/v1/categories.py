from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from app.api.dependencies import (
    AppSettings,
    RequestSession,
    reject_body,
    reject_query,
    validate_list_request,
    validate_write_request,
)
from app.api.responses import BEARER_CHALLENGE_HEADER, RESPONSE_HEADERS
from app.api.v1.auth import Administrator, AuthenticatedIdentity
from app.schemas.categories import (
    CategoriesPage,
    CategoryActivationPatch,
    CategoryCreate,
    CategoryFilters,
    CategoryPatch,
    CategoryResponse,
)
from app.schemas.common import MAX_BIGINT_ID, DecimalInput
from app.schemas.errors import ErrorEnvelope
from app.services import categories


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorEnvelope, "description": description, "headers": RESPONSE_HEADERS}


_AUTHENTICATION = {
    **_error("AUTHENTICATION_REQUIRED, INVALID_TOKEN, TOKEN_EXPIRED ou TOKEN_REVOKED"),
    "headers": {**RESPONSE_HEADERS, **BEARER_CHALLENGE_HEADER},
}
_OK = {"headers": RESPONSE_HEADERS}
_NOT_FOUND = _error("CATEGORY_NOT_FOUND")
_CONFLICT = _error("CATEGORY_ALREADY_EXISTS")
_WRITE_ERRORS: dict[int | str, dict[str, Any]] = {403: _error("FORBIDDEN")}

router = APIRouter(
    prefix="/categories",
    tags=["Categorias"],
    responses={
        400: _error("BAD_REQUEST"),
        401: _AUTHENTICATION,
        413: _error("PAYLOAD_TOO_LARGE"),
        415: _error("UNSUPPORTED_MEDIA_TYPE"),
        422: _error("VALIDATION_ERROR"),
        500: _error("INTERNAL_SERVER_ERROR"),
        503: _error("SERVICE_UNAVAILABLE"),
    },
)
CategoryId = Annotated[DecimalInput, Path(ge=1, le=MAX_BIGINT_ID)]


def visible_target(_actor: Administrator, id: CategoryId, session: RequestSession) -> int:
    categories.ensure_category_exists(session, id)
    return id


VisibleTarget = Annotated[int, Depends(visible_target)]


@router.post(
    "",
    status_code=201,
    summary="Cadastrar categoria",
    responses={
        **_WRITE_ERRORS,
        201: {
            "description": "Categoria criada",
            "headers": {
                **RESPONSE_HEADERS,
                "Location": {"schema": {"type": "string"}, "example": "/api/v1/categories/42"},
            },
        },
        409: _CONFLICT,
    },
)
def create_category(
    request: Request,
    response: Response,
    actor: Administrator,
    session: RequestSession,
    settings: AppSettings,
    data: CategoryCreate,
) -> CategoryResponse:
    validate_write_request(request)
    category = categories.create_category(session, settings, actor, data)
    response.headers["Location"] = f"{settings.api_prefix}/categories/{category.id}"
    return category


@router.get("", summary="Listar categorias visíveis", responses={200: _OK})
def list_categories(
    request: Request,
    identity: AuthenticatedIdentity,
    session: RequestSession,
    filters: Annotated[CategoryFilters, Query()],
) -> CategoriesPage:
    validate_list_request(request)
    return categories.list_categories(session, filters, identity.role)


@router.get("/{id}", summary="Consultar categoria visível", responses={200: _OK, 404: _NOT_FOUND})
def get_category(
    request: Request, identity: AuthenticatedIdentity, session: RequestSession, id: CategoryId
) -> CategoryResponse:
    category = categories.get_category(session, id, identity.role)
    reject_query(request)
    reject_body(request)
    return category


@router.patch(
    "/{id}",
    summary="Editar categoria",
    responses={**_WRITE_ERRORS, 200: _OK, 404: _NOT_FOUND, 409: _CONFLICT},
)
def update_category(
    request: Request,
    actor: Administrator,
    target: VisibleTarget,
    session: RequestSession,
    settings: AppSettings,
    data: CategoryPatch,
) -> CategoryResponse:
    validate_write_request(request)
    return categories.update_category(session, settings, actor, target, data)


@router.patch(
    "/{id}/activation",
    summary="Alterar situação de categoria",
    responses={**_WRITE_ERRORS, 200: _OK, 404: _NOT_FOUND},
)
def change_activation(
    request: Request,
    actor: Administrator,
    target: VisibleTarget,
    session: RequestSession,
    settings: AppSettings,
    data: CategoryActivationPatch,
) -> CategoryResponse:
    validate_write_request(request)
    return categories.change_activation(session, settings, actor, target, data.is_active)
