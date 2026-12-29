from typing import Any

from app.schemas.errors import ErrorEnvelope

RESPONSE_HEADERS = {
    "Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}},
    "X-Request-ID": {"schema": {"type": "string", "format": "uuid"}},
    "X-Content-Type-Options": {"schema": {"type": "string", "enum": ["nosniff"]}},
}
BEARER_CHALLENGE_HEADER = {"WWW-Authenticate": {"schema": {"type": "string", "enum": ["Bearer"]}}}


def documented_error(description: str) -> dict[str, Any]:
    return {"model": ErrorEnvelope, "description": description, "headers": RESPONSE_HEADERS}
