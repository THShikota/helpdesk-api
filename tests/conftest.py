from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.targets import TestDatabaseSettings
from app.main import create_app


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-postgres-integration",
        action="store_true",
        help="Executa integração somente no PostgreSQL de testes autorizado.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-postgres-integration"):
        return
    for item in items:
        if item.get_closest_marker("postgres_integration"):
            item.add_marker(
                pytest.mark.skip(reason="Requer execução opt-in em PostgreSQL isolado.")
            )


@pytest.fixture(autouse=True)
def clean_settings_environment(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    if request.node.get_closest_marker("postgres_integration"):
        return
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    for field in TestDatabaseSettings.model_fields:
        monkeypatch.delenv(f"TEST_{field.upper()}", raising=False)


@pytest.fixture
def settings() -> Settings:
    return Settings(environment="test")


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client
