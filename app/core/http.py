import json
import logging
import re
from collections.abc import Sequence
from contextlib import suppress
from email.message import Message as MediaHeaders
from time import perf_counter
from urllib.parse import parse_qsl, unquote_to_bytes
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.exceptions import error_response
from app.core.security.config import SecurityConfigurationError
from app.db.session import (
    CommitOutcomeUnknownError,
    DatabaseUnavailableError,
    is_transient_database_error,
)
from app.domain.auth import AuthenticationUnavailableError

HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}


def reject_non_json_value(_: str) -> None:
    raise ValueError("Valor sem representação em JSON.")


class CORSPolicyMiddleware(CORSMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "OPTIONS":
            headers = Headers(scope=scope)
            if "origin" in headers and "access-control-request-method" in headers:
                response = self.preflight_response(headers)
                if response.status_code == 400:
                    cors_headers = {
                        name: value
                        for name, value in response.headers.items()
                        if name.startswith("access-control-") or name == "vary"
                    }
                    await error_response(400, scope["state"]["request_id"], headers=cors_headers)(
                        scope, receive, send
                    )
                else:
                    await response(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings, logger: logging.Logger) -> None:
        self.app = app
        self.settings = settings
        self.logger = logger

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        supplied = Headers(scope=scope).getlist("x-request-id")
        request_id = str(uuid4())
        if len(supplied) == 1 and len(supplied[0]) <= 45:
            with suppress(ValueError):
                request_id = str(UUID(supplied[0]))
        scope.setdefault("state", {})["request_id"] = request_id
        started = perf_counter()
        status = 500

        async def send_response(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers["X-Content-Type-Options"] = "nosniff"
                path = scope.get("path", "")
                if status >= 400 or path.startswith(("/health/", self.settings.api_prefix + "/")):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        finally:
            method = scope.get("method", "")
            template = getattr(scope.get("route"), "path", scope["state"].get("route_template"))
            transaction = (
                {"commit_outcome": "unknown"}
                if scope["state"].get("commit_outcome_unknown")
                else {}
            )
            self.logger.log(
                logging.ERROR if status >= 500 else logging.INFO,
                "http_request",
                extra={
                    "request_fields": {
                        "application": self.settings.app_name,
                        "environment": self.settings.environment,
                        "request_id": request_id,
                        "method": method if method in HTTP_METHODS else "<outro>",
                        "route": template or "<sem rota>",
                        "status": status,
                        "duration_ms": round((perf_counter() - started) * 1000, 3),
                        **transaction,
                    }
                },
            )


class HTTPPolicyMiddleware:
    def __init__(
        self, app: ASGIApp, routes: Sequence[BaseRoute], body_limit: int, form_path: str
    ) -> None:
        self.app = app
        self.routes = routes
        self.body_limit = body_limit
        self.form_path = form_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def track_response(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        request_id = scope["state"]["request_id"]
        try:
            for route in self.routes:
                match, child_scope = route.matches(scope)
                if match is not Match.FULL:
                    continue
                matched_route = child_scope.get("route", route)
                scope["state"]["route_template"] = getattr(matched_route, "path", "<sem rota>")
                status, body = await self.read_body(scope, receive)
                if status is not None:
                    await error_response(status, request_id)(scope, receive, track_response)
                    return
                if body is None:
                    return

                async def replay_body() -> Message:
                    nonlocal body
                    if body is not None:
                        message = {"type": "http.request", "body": body, "more_body": False}
                        body = None
                        return message
                    return await receive()

                await self.app(scope, replay_body, track_response)
                return

            # A decisão de rota ou método precede a inspeção do corpo.
            await self.app(scope, receive, track_response)
            return
        except CommitOutcomeUnknownError:
            scope["state"]["commit_outcome_unknown"] = True
            status = 503
        except (
            AuthenticationUnavailableError,
            DatabaseUnavailableError,
            DatabaseTimeout,
            SecurityConfigurationError,
        ):
            status = 503
        except DBAPIError as exc:
            status = 503 if is_transient_database_error(exc) else 500
        except Exception:
            status = 500

        if started:
            # Cabeçalhos já enviados não podem ser substituídos por um envelope de erro.
            raise RuntimeError("Falha após início da resposta HTTP.") from None
        await error_response(status, request_id)(scope, receive, track_response)

    async def read_body(self, scope: Scope, receive: Receive) -> tuple[int | None, bytes | None]:
        headers = Headers(scope=scope)
        declared = headers.getlist("content-length")
        if declared:
            if len(declared) != 1 or not re.fullmatch(r"[0-9]+", declared[0]):
                return 400, None
            digits = declared[0].lstrip("0")
            if len(digits) > len(str(self.body_limit)) or int(digits or "0") > self.body_limit:
                return 413, None

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None, None
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.body_limit:
                return 413, None
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        if body:
            form = scope["path"] == self.form_path and scope["method"] == "POST"
            expected_media = "application/x-www-form-urlencoded" if form else "application/json"
            media = MediaHeaders()
            media["content-type"] = headers.get("content-type", "")
            if (
                media.get_content_type() != expected_media
                or media.get_content_charset("utf-8") != "utf-8"
                or headers.get("content-encoding", "identity").lower() != "identity"
            ):
                return 415, None
            try:
                if form:
                    if re.search(rb"%(?![0-9a-fA-F]{2})", body):
                        return 400, None
                    scope["state"]["login_form"] = parse_qsl(
                        body.decode("utf-8"),
                        keep_blank_values=True,
                        strict_parsing=True,
                        errors="strict",
                    )
                else:

                    def track_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
                        result = dict(pairs)
                        if len(result) != len(pairs):
                            scope["state"]["duplicate_json_keys"] = True
                        return result

                    scope["state"]["json_body"] = json.loads(
                        body.decode("utf-8"),
                        parse_constant=reject_non_json_value,
                        object_pairs_hook=track_keys,
                    )
            except (ValueError, RecursionError):
                return 400, None

        query = scope.get("query_string", b"")
        try:
            if re.search(rb"%(?![0-9a-fA-F]{2})", query):
                return 400, None
            unquote_to_bytes(query).decode("utf-8")
        except UnicodeDecodeError:
            return 400, None
        return None, bytes(body)
