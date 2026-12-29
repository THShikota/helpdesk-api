from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response

from app.api.dependencies import (
    AppSettings,
    RequestSession,
    reject_body,
    reject_query,
    validate_list_request,
    validate_write_request,
)
from app.api.responses import BEARER_CHALLENGE_HEADER, RESPONSE_HEADERS
from app.api.v1.auth import Administrator
from app.schemas.common import MAX_BIGINT_ID, DecimalInput
from app.schemas.errors import ErrorEnvelope
from app.schemas.users import (
    UserActivationPatch,
    UserCreate,
    UserFilters,
    UserProfilePatch,
    UserResponse,
    UserRolePatch,
    UsersPage,
)
from app.services import users

_OK: dict[int | str, dict[str, Any]] = {200: {"headers": RESPONSE_HEADERS}}

router = APIRouter(
    prefix="/users",
    tags=["Usuários"],
    responses={
        400: {"model": ErrorEnvelope, "description": "Requisição malformada"},
        401: {
            "model": ErrorEnvelope,
            "description": "Falha de autenticação",
            "headers": {**RESPONSE_HEADERS, **BEARER_CHALLENGE_HEADER},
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
UserId = Annotated[DecimalInput, Path(ge=1, le=MAX_BIGINT_ID)]


def visible_target(_actor: Administrator, id: UserId, session: RequestSession) -> int:
    users.ensure_user_exists(session, id)
    return id


VisibleTarget = Annotated[int, Depends(visible_target)]


@router.post(
    "",
    status_code=201,
    summary="Cadastrar usuário",
    responses={
        201: {
            "description": "Usuário criado",
            "headers": {
                **RESPONSE_HEADERS,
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
    validate_write_request(request)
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
    validate_list_request(request)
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
    validate_write_request(request)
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
    validate_write_request(request)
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
    validate_write_request(request)
    return users.change_activation(session, settings, actor, target, data.is_active)
