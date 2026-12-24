from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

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


def error_response(
    status: int,
    request_id: str,
    *,
    headers: dict[str, str] | None = None,
    details: list[ErrorDetail] | None = None,
) -> JSONResponse:
    code, message = ERRORS[status]
    payload = ErrorEnvelope(
        error=ErrorContent(code=code, message=message, request_id=request_id, details=details)
    )
    return JSONResponse(payload.model_dump(exclude_none=True), status_code=status, headers=headers)


def register_handlers(app: FastAPI) -> None:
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
