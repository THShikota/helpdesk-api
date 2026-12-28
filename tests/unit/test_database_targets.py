from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic.util import CommandError
from pydantic import SecretStr, ValidationError
from sqlalchemy import Connection

from app.core.config import Settings
from app.db.migration import require_downgrade_permission
from app.db.targets import TestDatabaseSettings as TargetProfile
from app.db.targets import UnsafeDatabaseTarget, load_database_target

ENDPOINT = "ep-test.example.neon.tech"
ROLE = "helpdesk_test_role"


def profile(*, host=ENDPOINT, role=ROLE, reset=False, url=None) -> TargetProfile:
    return TargetProfile(
        database_url=SecretStr(url or f"postgresql://{ROLE}:fictitious@{ENDPOINT}/helpdesk_test"),
        database_host=host,
        database_role=role,
        allow_database_reset=reset,
    )


def test_test_profile_requires_explicit_environment_and_separate_url() -> None:
    with pytest.raises(UnsafeDatabaseTarget, match="ambiente"):
        load_database_target(Settings(), expected_environment="test")
    with pytest.raises(ValidationError, match="database_url"):
        load_database_target(Settings(environment="test"))


@pytest.mark.parametrize(
    "configured",
    [
        {"host": "ep-development.example.neon.tech"},
        {"role": "other"},
        {"url": f"postgresql://{ROLE}:fictitious@{ENDPOINT}:5433/helpdesk_test"},
        {"url": f"postgresql://{ROLE}:fictitious@{ENDPOINT}/helpdesk_dev"},
        {"url": f"postgresql://{ROLE}:fictitious@{ENDPOINT}/helpdesk_prod"},
    ],
)
def test_rejects_wrong_test_targets(configured) -> None:
    with pytest.raises(UnsafeDatabaseTarget):
        load_database_target(Settings(environment="test"), test_settings=profile(**configured))


def test_rejects_reusing_development_neon_endpoint() -> None:
    settings = Settings(
        environment="test",
        database_url=SecretStr(f"postgresql://dev:different@{ENDPOINT}/helpdesk_dev"),
    )
    with pytest.raises(UnsafeDatabaseTarget, match="exclusiva"):
        load_database_target(settings, test_settings=profile())


def test_test_profile_and_reset_are_separate() -> None:
    settings = Settings(environment="test")
    target = load_database_target(settings, test_settings=profile())
    assert target.database.settings.database_url == profile().database_url
    with pytest.raises(UnsafeDatabaseTarget, match="autorização"):
        target.require_reset_permission()
    load_database_target(settings, test_settings=profile(reset=True)).require_reset_permission()


@pytest.mark.parametrize(
    ("host", "tls", "identity", "expected"),
    [
        (ENDPOINT, True, ("helpdesk_test", ROLE, ROLE, 170012, "UTF8", "public", True), None),
        ("other.example", True, (), "endpoint"),
        (ENDPOINT, False, (), "TLS"),
        (
            ENDPOINT,
            True,
            ("helpdesk_dev", ROLE, ROLE, 170012, "UTF8", "public", True),
            "divergente",
        ),
        (
            ENDPOINT,
            True,
            ("helpdesk_test", ROLE, "wrong", 170012, "UTF8", "public", True),
            "divergente",
        ),
        (
            ENDPOINT,
            True,
            ("helpdesk_test", ROLE, ROLE, 160012, "UTF8", "public", True),
            "divergente",
        ),
        (
            ENDPOINT,
            True,
            ("helpdesk_test", ROLE, ROLE, 170012, "UTF8", "public", False),
            "divergente",
        ),
    ],
)
def test_verifies_actual_connection_identity(host, tls, identity, expected) -> None:
    target = load_database_target(Settings(environment="test"), test_settings=profile(reset=True))
    connection = Mock(spec=Connection)
    connection.connection.driver_connection = SimpleNamespace(
        info=SimpleNamespace(host=host, port=5432), pgconn=SimpleNamespace(ssl_in_use=tls)
    )
    connection.execute.return_value.one.return_value = identity
    if expected:
        with pytest.raises(UnsafeDatabaseTarget, match=expected):
            target.verify(connection)
    else:
        target.verify(connection)
        assert "current_database()" in str(connection.execute.call_args.args[0])


def test_development_bootstrap_configuration_before_connecting() -> None:
    with pytest.raises(UnsafeDatabaseTarget, match="Configure"):
        load_database_target(Settings())
    with pytest.raises(UnsafeDatabaseTarget, match="nome"):
        load_database_target(Settings(database_url=SecretStr("postgresql://u:p@localhost/other")))
    target = load_database_target(
        Settings(database_url=SecretStr("postgresql://u:p@localhost/helpdesk_dev"))
    )
    assert target.url.database == "helpdesk_dev"
    with pytest.raises(UnsafeDatabaseTarget, match="teste"):
        target.require_reset_permission()


def test_alembic_downgrade_guard(monkeypatch) -> None:
    context = SimpleNamespace(is_offline_mode=lambda: False, config=SimpleNamespace(attributes={}))
    monkeypatch.setattr("app.db.migration.context", context)
    with pytest.raises(CommandError, match="Downgrade online"):
        require_downgrade_permission()
    context.config.attributes["verified_test_reset"] = True
    require_downgrade_permission()
    context.config.attributes.clear()
    context.is_offline_mode = lambda: True
    require_downgrade_permission()
