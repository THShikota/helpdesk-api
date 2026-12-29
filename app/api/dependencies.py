from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.config import Settings
from app.db.session import Database


def get_session(request: Request) -> Iterator[Session]:
    database: Database = request.app.state.database
    with database.sessions() as session:
        try:
            yield session
        finally:
            if session.in_transaction():
                session.rollback()


RequestSession = Annotated[Session, Depends(get_session)]


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(get_settings)]


def invalid_request(source: str) -> RequestValidationError:
    return RequestValidationError([{"type": "value_error", "loc": (source,)}])


def reject_query(request: Request) -> None:
    if request.scope["query_string"]:
        raise invalid_request("query")


def reject_body(request: Request) -> None:
    if hasattr(request.state, "json_body"):
        raise invalid_request("body")


def reject_duplicate_json(request: Request) -> None:
    if getattr(request.state, "duplicate_json_keys", False):
        raise invalid_request("body")


def validate_write_request(request: Request) -> None:
    reject_query(request)
    reject_duplicate_json(request)


def validate_list_request(request: Request) -> None:
    reject_body(request)
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise invalid_request("query")
