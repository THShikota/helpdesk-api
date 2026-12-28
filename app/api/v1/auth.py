from ipaddress import IPv6Address, ip_address
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.dependencies import get_session
from app.core.config import Settings
from app.core.security.accounts import AccountKeys
from app.core.security.tokens import AccessTokenClaims, AccessTokens
from app.domain.auth import (
    AuthenticationError,
    AuthenticationUnavailableError,
    AuthFailure,
    HostAddress,
)
from app.schemas.auth import AccessTokenResponse, LoginInput, MeResponse, PasswordChangeInput
from app.schemas.errors import ErrorEnvelope
from app.services import auth

LOGIN_PATH = "/auth/login"
router = APIRouter(tags=["Autenticação"])
_bearer = HTTPBearer(auto_error=False, bearerFormat="JWT")
_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorEnvelope, "description": "Requisição malformada"},
    401: {
        "model": ErrorEnvelope,
        "description": "Falha de autenticação",
        "headers": {"WWW-Authenticate": {"schema": {"type": "string", "enum": ["Bearer"]}}},
    },
    413: {"model": ErrorEnvelope, "description": "Corpo excede o limite"},
    415: {"model": ErrorEnvelope, "description": "Tipo de conteúdo incompatível"},
    422: {"model": ErrorEnvelope, "description": "Dados inválidos"},
    500: {"model": ErrorEnvelope, "description": "Falha interna"},
    503: {"model": ErrorEnvelope, "description": "Serviço temporariamente indisponível"},
}

RequestSession = Annotated[Session, Depends(get_session)]


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(_settings)]


def _tokens(settings: AppSettings) -> AccessTokens:
    return AccessTokens(settings)


def _login_keys(settings: AppSettings) -> AccountKeys:
    if settings.login_suspended:
        raise AuthenticationUnavailableError("Login suspenso para rotação emergencial.")
    return AccountKeys(settings)


def _bearer_value(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    headers = request.headers.getlist("authorization")
    if not headers:
        raise AuthenticationError(AuthFailure.REQUIRED)
    if len(headers) != 1 or credentials is None:
        raise AuthenticationError(AuthFailure.INVALID_TOKEN)
    token = credentials.credentials.lstrip(" ")
    if not token or any(char.isspace() for char in token):
        raise AuthenticationError(AuthFailure.INVALID_TOKEN)
    return token


def _claims(
    token: Annotated[str, Depends(_bearer_value)],
    tokens: Annotated[AccessTokens, Depends(_tokens)],
) -> AccessTokenClaims:
    return auth.validate_token(tokens, token)


TokenIdentity = Annotated[AccessTokenClaims, Depends(_claims)]


def current_identity(claims: TokenIdentity, session: RequestSession) -> MeResponse:
    return auth.identify_user(session, claims)


AuthenticatedIdentity = Annotated[MeResponse, Depends(current_identity)]


def _incoming_ip(request: Request) -> HostAddress:
    # Confiar no cliente do escopo ASGI. O servidor decide se um proxy é confiável.
    host = request.client.host if request.client is not None else ""
    try:
        if "%" in host:
            raise ValueError("Endereço com zona local.")
        address = ip_address(host)
    except ValueError:
        raise AuthenticationUnavailableError("Endereço do cliente indisponível.") from None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _invalid_request(source: str) -> RequestValidationError:
    return RequestValidationError([{"type": "value_error", "loc": (source,)}])


def _reject_query(request: Request) -> None:
    if request.scope["query_string"]:
        raise _invalid_request("query")


def _login_input(request: Request) -> LoginInput:
    _reject_query(request)
    pairs: list[tuple[str, str]] = getattr(request.state, "login_form", [])
    form = dict(pairs)
    if len(pairs) != len(form):
        raise _invalid_request("body")
    try:
        return LoginInput.model_validate(form)
    except ValidationError as exc:
        raise RequestValidationError(
            exc.errors(include_input=False, include_context=False)
        ) from None


def _password_change_input(
    request: Request, _identity: AuthenticatedIdentity
) -> PasswordChangeInput:
    _reject_query(request)
    if getattr(request.state, "duplicate_json_keys", False):
        raise _invalid_request("body")
    try:
        return PasswordChangeInput.model_validate(getattr(request.state, "json_body", None))
    except ValidationError as exc:
        raise RequestValidationError(
            exc.errors(include_input=False, include_context=False)
        ) from None


@router.post(
    LOGIN_PATH,
    summary="Autenticar usuário",
    responses={
        **_ERROR_RESPONSES,
        429: {
            "model": ErrorEnvelope,
            "description": "Limite temporário de tentativas",
            "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {"schema": LoginInput.model_json_schema()}
            },
        },
    },
)
def login(
    credentials: Annotated[LoginInput, Depends(_login_input)],
    keys: Annotated[AccountKeys, Depends(_login_keys)],
    tokens: Annotated[AccessTokens, Depends(_tokens)],
    ip: Annotated[HostAddress, Depends(_incoming_ip)],
    session: RequestSession,
    settings: AppSettings,
) -> AccessTokenResponse:
    return auth.login(session, settings, credentials, ip, tokens, keys)


@router.get("/auth/me", summary="Consultar identidade autenticada", responses=_ERROR_RESPONSES)
def me(request: Request, identity: AuthenticatedIdentity) -> MeResponse:
    _reject_query(request)
    if hasattr(request.state, "json_body"):
        raise _invalid_request("body")
    return identity


@router.post(
    "/auth/change-password",
    status_code=204,
    response_class=Response,
    summary="Alterar a própria senha",
    responses=_ERROR_RESPONSES,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": PasswordChangeInput.model_json_schema()}},
        },
    },
)
def change_password(
    passwords: Annotated[PasswordChangeInput, Depends(_password_change_input)],
    claims: TokenIdentity,
    session: RequestSession,
    settings: AppSettings,
) -> Response:
    auth.change_password(session, settings, claims, passwords)
    return Response(status_code=204)
