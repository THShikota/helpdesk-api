from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response

from app.api.dependencies import (
    AppSettings,
    RequestSession,
    invalid_request,
    reject_body,
    reject_duplicate_json,
    reject_query,
)
from app.api.v1.auth import AuthenticatedIdentity, TokenIdentity
from app.core.security.tokens import AccessTokenClaims
from app.domain.users import require_admin
from app.schemas.errors import ErrorEnvelope
from app.schemas.users import (
    MAX_USER_ID,
    DecimalInput,
    UserActivationPatch,
    UserCreate,
    UserFilters,
    UserProfilePatch,
    UserResponse,
    UserRolePatch,
    UsersPage,
)
from app.services import users

_RESPONSE_HEADERS = {
    "Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}},
    "X-Request-ID": {"schema": {"type": "string", "format": "uuid"}},
    "X-Content-Type-Options": {"schema": {"type": "string", "enum": ["nosniff"]}},
}
_OK: dict[int | str, dict[str, Any]] = {200: {"headers": _RESPONSE_HEADERS}}

router = APIRouter(
    prefix="/users",
    tags=["Usuários"],
    responses={
        400: {"model": ErrorEnvelope, "description": "Requisição malformada"},
        401: {
            "model": ErrorEnvelope,
            "description": "Falha de autenticação",
            "headers": {
                **_RESPONSE_HEADERS,
                "WWW-Authenticate": {"schema": {"type": "string", "enum": ["Bearer"]}},
            },
        },
        403: {"model": ErrorEnvelope, "description": "Operação restrita a administradores"},
        413: {"model": ErrorEnvelope, "description": "Corpo excede o limite"},
        415: {"model": ErrorEnvelope, "description": "Tipo de conteúdo incompatível"},
        422: {"model": ErrorEnvelope, "description": "Dados inválidos"},
        500: {"model": ErrorEnvelope, "description": "Falha interna"},
        503: {"model": ErrorEnvelope, "description": "Serviço temporariamente indisponível"},
    },
)
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorEnvelope, "description": "USER_NOT_FOUND"},
}
_ELIGIBILITY_CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorEnvelope, "description": "LAST_ACTIVE_ADMIN ou USER_HAS_ACTIVE_TICKETS"},
}
_DUPLICATE_EMAIL = {"model": ErrorEnvelope, "description": "EMAIL_ALREADY_EXISTS"}
UserId = Annotated[DecimalInput, Path(ge=1, le=MAX_USER_ID)]


def require_administrator(
    identity: AuthenticatedIdentity, claims: TokenIdentity
) -> AccessTokenClaims:
    require_admin(identity.role)
    return claims


Administrator = Annotated[AccessTokenClaims, Depends(require_administrator)]


def visible_target(_actor: Administrator, id: UserId, session: RequestSession) -> int:
    users.ensure_user_exists(session, id)
    return id


VisibleTarget = Annotated[int, Depends(visible_target)]


def _validate_write_request(request: Request) -> None:
    reject_query(request)
    reject_duplicate_json(request)


@router.post(
    "",
    status_code=201,
    summary="Cadastrar usuário",
    responses={
        201: {
            "description": "Usuário criado",
            "headers": {
                **_RESPONSE_HEADERS,
                "Location": {"schema": {"type": "string"}, "example": "/api/v1/users/42"},
            },
        },
        409: _DUPLICATE_EMAIL,
    },
)
def create_user(
    request: Request,
    response: Response,
    actor: Administrator,
    session: RequestSession,
    settings: AppSettings,
    data: Annotated[
        UserCreate,
        Body(
            examples=[
                {
                    "name": "Pessoa Exemplo",
                    "email": "pessoa@example.com",
                    "password": "SenhaFicticia-2026",
                    "role": "AGENT",
                }
            ]
        ),
    ],
) -> UserResponse:
    _validate_write_request(request)
    user = users.create_user(session, settings, actor, data)
    response.headers["Location"] = f"{settings.api_prefix}/users/{user.id}"
    return user


@router.get("", summary="Listar usuários", responses=_OK)
def list_users(
    request: Request,
    _actor: Administrator,
    session: RequestSession,
    filters: Annotated[UserFilters, Query()],
) -> UsersPage:
    reject_body(request)
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise invalid_request("query")
    return users.list_users(session, filters)


@router.get("/{id}", summary="Consultar usuário", responses={**_OK, **_NOT_FOUND})
def get_user(
    request: Request,
    _actor: Administrator,
    session: RequestSession,
    id: UserId,
) -> UserResponse:
    user = users.get_user(session, id)
    reject_query(request)
    reject_body(request)
    return user


@router.patch(
    "/{id}",
    summary="Atualizar cadastro de usuário",
    responses={**_OK, **_NOT_FOUND, 409: _DUPLICATE_EMAIL},
)
def update_profile(
    request: Request,
    actor: Administrator,
    target: VisibleTarget,
    session: RequestSession,
    settings: AppSettings,
    data: UserProfilePatch,
) -> UserResponse:
    _validate_write_request(request)
    return users.update_profile(session, settings, actor, target, data)


@router.patch(
    "/{id}/role",
    summary="Alterar perfil de usuário",
    responses={**_OK, **_NOT_FOUND, **_ELIGIBILITY_CONFLICT},
)
def change_role(
    request: Request,
    actor: Administrator,
    target: VisibleTarget,
    session: RequestSession,
    settings: AppSettings,
    data: UserRolePatch,
) -> UserResponse:
    _validate_write_request(request)
    return users.change_role(session, settings, actor, target, data.role)


@router.patch(
    "/{id}/activation",
    summary="Alterar situação de usuário",
    responses={**_OK, **_NOT_FOUND, **_ELIGIBILITY_CONFLICT},
)
def change_activation(
    request: Request,
    actor: Administrator,
    target: VisibleTarget,
    session: RequestSession,
    settings: AppSettings,
    data: UserActivationPatch,
) -> UserResponse:
    _validate_write_request(request)
    return users.change_activation(session, settings, actor, target, data.is_active)
