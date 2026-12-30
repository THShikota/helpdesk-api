import json
from uuid import UUID

import pytest
from fastapi import Body, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.main import create_app

REQUEST_ID = "4c48d29d-2c97-489e-ac79-1bf21ef7b81f"


def test_documentation_and_operational_openapi(client: TestClient) -> None:
    assert "swagger-ui" in client.get("/docs").text
    assert "redoc" in client.get("/redoc").text
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "HelpDesk API"
    assert schema["info"]["version"] == "0.1.0"
    assert set(schema["paths"]) == {
        "/health/live",
        "/health/ready",
        "/api/v1/auth/login",
        "/api/v1/auth/me",
        "/api/v1/auth/change-password",
        "/api/v1/users",
        "/api/v1/users/{id}",
        "/api/v1/users/{id}/role",
        "/api/v1/users/{id}/activation",
        "/api/v1/categories",
        "/api/v1/categories/{id}",
        "/api/v1/categories/{id}/activation",
        "/api/v1/tickets",
        "/api/v1/tickets/{id}",
        "/api/v1/tickets/{id}/assign",
        "/api/v1/tickets/{id}/reassign",
        "/api/v1/tickets/{id}/priority",
        "/api/v1/tickets/{id}/transitions",
    }
    assert "503" in schema["paths"]["/health/ready"]["get"]["responses"]
    assert client.get("/api/v1/users").status_code == 401


def test_cors_preflight_and_disallowed_origin() -> None:
    app = create_app(Settings(cors_origins=("https://client.example",)))
    with TestClient(app) as client:
        allowed = client.options(
            "/health/live",
            headers={
                "Origin": "https://client.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Request-ID",
                "X-Request-ID": REQUEST_ID,
            },
        )
        denied = client.get("/health/live", headers={"Origin": "https://other.example"})
        denied_preflight = client.options(
            "/health/live",
            headers={"Origin": "https://other.example", "Access-Control-Request-Method": "GET"},
        )
        error = client.get("/missing", headers={"Origin": "https://client.example"})
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://client.example"
    assert allowed.headers["x-request-id"] == REQUEST_ID
    assert "access-control-allow-origin" not in denied.headers
    assert denied_preflight.status_code == 400
    assert denied_preflight.json()["error"]["code"] == "BAD_REQUEST"
    assert "access-control-allow-origin" not in denied_preflight.headers
    assert error.headers["access-control-allow-origin"] == "https://client.example"


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/missing", 404, "NOT_FOUND"),
        ("POST", "/health/live", 405, "METHOD_NOT_ALLOWED"),
        ("GET", "/health/live?bad=%ZZ", 400, "BAD_REQUEST"),
    ],
)
def test_http_errors_and_correlation(
    client: TestClient, method: str, path: str, status: int, code: str
) -> None:
    response = client.request(method, path, headers={"X-Request-ID": REQUEST_ID})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["request_id"] == REQUEST_ID
    assert response.headers["x-request-id"] == REQUEST_ID
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    if status == 405:
        assert "GET" in response.headers["allow"]


def test_http_body_precedence_and_stream_limit(client: TestClient) -> None:
    oversized = [b"x" * 32_768, b"x" * 32_768, b"x"]
    chunked = client.request(
        "GET", "/health/live", content=iter(oversized), headers={"Content-Type": "text/plain"}
    )
    exact = client.request(
        "GET",
        "/health/live",
        content=iter([b'"' + b"x" * 65_534 + b'"']),
        headers={"Content-Type": "application/json"},
    )
    declared = client.request("GET", "/health/live", content=b"x" * 65_537)
    unsupported = client.request(
        "GET", "/health/live", content="x", headers={"Content-Type": "text/plain"}
    )
    unknown = client.request("POST", "/health/live", content=b"x" * 65_537)
    assert chunked.status_code == declared.status_code == 413
    assert "content-length" not in chunked.request.headers
    # O limite permite exatamente 64 KiB, que seguem para a validação da rota.
    assert exact.status_code == 422
    assert unsupported.json()["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
    assert unsupported.status_code == 415
    assert unknown.status_code == 405


def test_health_rejects_query_parameters(client: TestClient) -> None:
    response = client.get("/health/live?unexpected=private-marker")
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "query"


def add_test_routes(app: FastAPI) -> None:
    @app.post("/private-test/{ticket_id}")
    def test_validation(ticket_id: int, number: int = Body()) -> dict[str, int]:
        return {"ticket_id": ticket_id, "number": number}

    @app.get("/simulate-failure")
    def simulate_failure() -> None:
        raise RuntimeError("postgresql://private-marker:secret@example.invalid/secret")

    @app.get("/simulate-db-failure")
    def simulate_db_failure() -> None:
        raise OperationalError(None, None, Exception("private-marker"))

    @app.get("/simulate-401")
    def simulate_401() -> None:
        raise HTTPException(401, detail="private-marker")

    @app.get("/simulate-429")
    def simulate_429() -> None:
        raise HTTPException(429, headers={"Retry-After": "5", "Untrusted": "private-marker"})


def test_parsing_validation_and_replay(settings: Settings) -> None:
    app = create_app(settings)
    add_test_routes(app)
    with TestClient(app) as client:
        success = client.post("/private-test/1", json=2)
        invalid = client.post("/private-test/1", json="private-marker")
        malformed = client.post(
            "/private-test/1",
            content="{private-marker",
            headers={"Content-Type": "application/json"},
        )
    assert success.json() == {"ticket_id": 1, "number": 2}
    assert invalid.status_code == 422
    assert invalid.json()["error"]["details"][0]["field"] == "body"
    assert malformed.status_code == 400
    assert "private-marker" not in invalid.text + malformed.text


def test_safe_logging_and_unexpected_error(
    capsys: pytest.CaptureFixture[str], settings: Settings
) -> None:
    app = create_app(settings)
    add_test_routes(app)
    with TestClient(app) as client:
        error = client.get(
            "/simulate-failure?token=private-marker",
            headers={"Authorization": "Bearer private-marker", "Cookie": "secret=private-marker"},
        )
        dependency = client.get("/simulate-db-failure")
        invalid_id = client.post(
            "/private-test/private-marker", json=2, headers={"X-Request-ID": "private-marker"}
        )
        unauthorized = client.get("/simulate-401")
        limited = client.get("/simulate-429")
    stderr = capsys.readouterr().err
    assert "private-marker" not in error.text + dependency.text + invalid_id.text + stderr
    assert error.status_code == 500
    assert error.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert dependency.status_code == 503
    assert unauthorized.headers["www-authenticate"] == "Bearer"
    assert limited.headers["retry-after"] == "5"
    assert "untrusted" not in limited.headers
    UUID(invalid_id.headers["x-request-id"])
    records = [json.loads(line) for line in stderr.splitlines()]
    assert records[0]["request_id"] == error.headers["x-request-id"]
    assert records[0]["timestamp"].endswith("+00:00")
    assert records[0]["level"] == "ERROR"
    assert records[0]["application"] == "HelpDesk API"
    assert records[0]["environment"] == "test"
    assert records[0]["method"] == "GET"
    assert records[0]["route"] == "/simulate-failure"
    assert records[0]["status"] == 500
    assert records[0]["duration_ms"] >= 0
    assert records[2]["route"] == "/private-test/{ticket_id}"
