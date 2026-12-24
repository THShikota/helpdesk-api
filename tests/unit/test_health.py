from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_live_does_not_call_database(settings: Settings) -> None:
    def unexpected_probe(_: float) -> bool:
        pytest.fail("Liveness não deve sondar o banco.")

    with TestClient(create_app(settings, database_probe=unexpected_probe)) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}
    assert response.headers["cache-control"] == "no-store"


def test_readiness_available(settings: Settings) -> None:
    with TestClient(create_app(settings, database_probe=lambda _: True)) as client:
        response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_without_database(client: TestClient) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "SERVICE_UNAVAILABLE",
            "message": "Serviço temporariamente indisponível.",
            "request_id": response.headers["x-request-id"],
        }
    }
    assert response.headers["cache-control"] == "no-store"


def test_readiness_driver_failure_is_redacted(settings: Settings) -> None:
    def unavailable(_: float) -> bool:
        raise OSError("private-marker")

    with TestClient(create_app(settings, database_probe=unavailable)) as client:
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert "private-marker" not in response.text


def test_readiness_timeout_keeps_only_one_probe_active() -> None:
    entered = Event()
    release = Event()
    calls = []

    def blocked(_: float) -> bool:
        calls.append(1)
        entered.set()
        return release.wait(5)

    settings = Settings(environment="test", readiness_timeout_seconds=0.1)
    with TestClient(create_app(settings, database_probe=blocked)) as client:
        try:
            assert client.get("/health/ready").status_code == 503
            assert entered.is_set()
            assert client.get("/health/live").status_code == 200
            assert client.get("/health/ready").status_code == 503
            assert calls == [1]
        finally:
            release.set()
