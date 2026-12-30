from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.categories import CategoryError, CategoryFailure
from app.domain.tickets import TicketError, TicketFailure
from app.domain.users import UserFailure, UserManagementError
from app.schemas.errors import ErrorContent, ErrorDetail, ErrorEnvelope

ERRORS = {
    400: ("BAD_REQUEST", "A requisição está malformada."),
    401: ("UNAUTHORIZED", "A autenticação é necessária."),
    403: ("FORBIDDEN", "A operação não é permitida."),
    404: ("NOT_FOUND", "O recurso solicitado não foi encontrado."),
    405: ("METHOD_NOT_ALLOWED", "O método não é permitido para este recurso."),
    413: ("PAYLOAD_TOO_LARGE", "O corpo da requisição excede o limite permitido."),
    415: ("UNSUPPORTED_MEDIA_TYPE", "O tipo de conteúdo não é suportado."),
    422: ("VALIDATION_ERROR", "Os dados da requisição são inválidos."),
    429: ("RATE_LIMIT_EXCEEDED", "O limite de tentativas foi atingido."),
    500: ("INTERNAL_SERVER_ERROR", "Ocorreu um erro interno."),
    503: ("SERVICE_UNAVAILABLE", "Serviço temporariamente indisponível."),
}

AUTH_MESSAGES = {
    AuthFailure.REQUIRED: "A autenticação é necessária.",
    AuthFailure.INVALID_CREDENTIALS: "Credenciais inválidas.",
    AuthFailure.INVALID_TOKEN: "Token inválido.",
    AuthFailure.EXPIRED_TOKEN: "Token expirado.",
    AuthFailure.REVOKED_TOKEN: "Token revogado.",
}
USER_ERRORS = {
    UserFailure.FORBIDDEN: (403, ERRORS[403][1]),
    UserFailure.NOT_FOUND: (404, "O usuário solicitado não foi encontrado."),
    UserFailure.DUPLICATE_EMAIL: (409, "O e-mail já está cadastrado."),
    UserFailure.LAST_ACTIVE_ADMIN: (409, "A operação deixaria o sistema sem administrador ativo."),
    UserFailure.HAS_ACTIVE_TICKETS: (409, "O analista possui chamados ativos atribuídos."),
}
CATEGORY_ERRORS = {
    CategoryFailure.NOT_FOUND: (404, "A categoria solicitada não foi encontrada."),
    CategoryFailure.DUPLICATE_NAME: (409, "O nome da categoria já está cadastrado."),
    CategoryFailure.INACTIVE: (409, "A categoria solicitada está inativa."),
}
TICKET_ERRORS = {
    TicketFailure.NOT_FOUND: (404, "O chamado solicitado não foi encontrado."),
    TicketFailure.FORBIDDEN: (403, ERRORS[403][1]),
    TicketFailure.NOT_EDITABLE: (409, "O chamado não pode ser editado no estado atual."),
    TicketFailure.AGENT_UNAVAILABLE: (409, "O analista indicado está indisponível."),
    TicketFailure.ALREADY_ASSIGNED: (409, "O chamado já possui um responsável."),
    TicketFailure.SAME_ASSIGNEE: (409, "O analista indicado já é o responsável pelo chamado."),
    TicketFailure.INVALID_TRANSITION: (409, "A transição de status solicitada não é permitida."),
}


def error_response(
    status: int,
    request_id: str,
    *,
    headers: dict[str, str] | None = None,
    details: list[ErrorDetail] | None = None,
    error: tuple[str, str] | None = None,
) -> JSONResponse:
    code, message = error if error is not None else ERRORS[status]
    payload = ErrorEnvelope(
        error=ErrorContent(code=code, message=message, request_id=request_id, details=details)
    )
    return JSONResponse(payload.model_dump(exclude_none=True), status_code=status, headers=headers)


def register_handlers(app: FastAPI) -> None:
    @app.exception_handler(TicketError)
    async def handle_ticket(request: Request, exc: TicketError) -> JSONResponse:
        status, message = TICKET_ERRORS[exc.reason]
        return error_response(status, request.state.request_id, error=(exc.reason.value, message))

    @app.exception_handler(CategoryError)
    async def handle_category(request: Request, exc: CategoryError) -> JSONResponse:
        status, message = CATEGORY_ERRORS[exc.reason]
        return error_response(status, request.state.request_id, error=(exc.reason.value, message))

    @app.exception_handler(UserManagementError)
    async def handle_user_management(request: Request, exc: UserManagementError) -> JSONResponse:
        status, message = USER_ERRORS[exc.reason]
        return error_response(status, request.state.request_id, error=(exc.reason.value, message))

    @app.exception_handler(AuthenticationError)
    async def handle_authentication(request: Request, exc: AuthenticationError) -> JSONResponse:
        request_id = request.state.request_id
        if exc.reason is AuthFailure.RATE_LIMITED:
            return error_response(429, request_id, headers={"Retry-After": str(exc.retry_after)})
        if exc.reason in {AuthFailure.INVALID_CURRENT_PASSWORD, AuthFailure.UNCHANGED_PASSWORD}:
            field = (
                "current_password"
                if exc.reason is AuthFailure.INVALID_CURRENT_PASSWORD
                else "new_password"
            )
            return error_response(
                422,
                request_id,
                details=[
                    ErrorDetail(
                        field=field, code="INVALID_VALUE", message="Verifique o valor informado."
                    )
                ],
            )
        return error_response(
            401,
            request_id,
            headers={"WWW-Authenticate": "Bearer"},
            error=(exc.reason.value, AUTH_MESSAGES[exc.reason]),
        )

    @app.exception_handler(HTTPException)
    async def handle_http(request: Request, exc: HTTPException) -> JSONResponse:
        status = exc.status_code if exc.status_code in ERRORS else 500
        allowed_headers = {405: "allow", 429: "retry-after"}
        headers = {
            name: value
            for name, value in (exc.headers or {}).items()
            if name.lower() == allowed_headers.get(status)
        }
        if status == HTTPStatus.UNAUTHORIZED:
            headers["WWW-Authenticate"] = "Bearer"
        return error_response(status, request.state.request_id, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        if any(item["type"] == "json_invalid" for item in exc.errors()):
            return error_response(400, request.state.request_id)
        details = []
        for item in exc.errors():
            source = item["loc"][0] if item["loc"] else "body"
            field = source if source in {"body", "query", "path", "header", "cookie"} else "body"
            details.append(
                ErrorDetail(
                    field=field, code="INVALID_VALUE", message="Verifique o valor informado."
                )
            )
        return error_response(422, request.state.request_id, details=details)
