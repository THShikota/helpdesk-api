from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from unittest.mock import Mock

from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.repositories import login_attempts, users

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
IP = ip_address("2001:db8::10")


def test_login_advisories_are_sorted_by_effective_key_and_deduplicated() -> None:
    session = Mock(spec=Session)
    current, previous = "a" * 64, "b" * 64
    login_attempts.lock_dimensions(session, (previous, current, previous), IP)
    first, second, address = session.execute.call_args_list
    for call in (first, second, address):
        assert str(call.args[0]) == "SELECT pg_advisory_xact_lock(:namespace, :key)"
    assert first.args[1]["namespace"] == second.args[1]["namespace"]
    assert first.args[1]["namespace"] != address.args[1]["namespace"]
    assert first.args[1]["key"] < second.args[1]["key"]
    session.reset_mock()
    login_attempts.lock_dimensions(session, (current, previous), IP)
    assert session.execute.call_args_list == [first, second, address]


def test_limits_use_one_window_with_an_exclusive_lower_and_inclusive_upper_bound() -> None:
    session = Mock(spec=Session)
    session.execute.return_value.scalar_one.return_value = NOW
    assert login_attempts.database_time(session) == NOW
    assert "clock_timestamp()" in str(session.execute.call_args.args[0])
    session.scalar.side_effect = [NOW, None]
    keys = "a" * 64, "b" * 64
    assert login_attempts.limiting_failures(session, keys, IP, NOW) == (NOW, None)
    for call, limit in zip(session.scalar.call_args_list, (5, 30), strict=True):
        compiled = call.args[0].compile(dialect=postgresql.dialect())
        statement, params = str(compiled), compiled.params
        assert "login_attempts.succeeded IS false" in statement
        assert "login_attempts.created_at > " in statement
        assert "login_attempts.created_at <= " in statement
        assert "ORDER BY login_attempts.created_at DESC, login_attempts.id DESC" in statement
        assert "DISTINCT" not in statement
        assert params == {
            ("account_key_1" if limit == 5 else "ip_address_1"): list(keys) if limit == 5 else IP,
            "created_at_1": NOW - timedelta(minutes=15),
            "created_at_2": NOW,
            "param_1": 1,
            "param_2": limit - 1,
        }
    assert "account_key IN" in str(session.scalar.call_args_list[0].args[0])


def test_login_insert_uses_explicit_instant_ip_and_current_key() -> None:
    session = Mock(spec=Session)
    login_attempts.record_attempt(session, "a" * 64, IP, NOW, succeeded=False)
    attempt = session.add.call_args.args[0]
    assert (attempt.account_key, attempt.ip_address, attempt.created_at, attempt.succeeded) == (
        "a" * 64,
        IP,
        NOW,
        False,
    )
    session.flush.assert_called_once_with()
    session.commit.assert_not_called()


def test_user_lookup_populates_existing_and_locks_only_when_requested() -> None:
    session = Mock(spec=Session)
    users.find_id_by_email(session, "person@example.com")
    assert "users.email =" in str(session.scalar.call_args.args[0])
    for lock in (False, True):
        users.get_user(session, 42, lock=lock)
        query = session.scalar.call_args.args[0]
        assert ("FOR UPDATE" in str(query)) == lock
        assert query.get_execution_options()["populate_existing"] is True


def test_password_update_sets_hash_version_and_timestamp_in_one_statement() -> None:
    session = Mock(spec=Session)
    users.replace_password(session, 42, "synthetic-hash")
    compiled = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "password_hash=" in sql and "token_version=(users.token_version +" in sql
    assert "updated_at=greatest(clock_timestamp(), users.updated_at)" in sql
    assert compiled.params == {"password_hash": "synthetic-hash", "token_version_1": 1, "id_1": 42}
    session.commit.assert_not_called()
