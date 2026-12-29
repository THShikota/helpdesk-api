from unittest.mock import Mock

from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.domain.enums import TicketStatus, UserRole
from app.models.users import User
from app.repositories import users
from app.schemas.users import UserFilters


def test_lock_users_uses_unique_sorted_ids_and_repopulates_locked_rows():
    session = Mock(spec=Session)
    actor, target = User(id=4), User(id=19)
    session.scalars.return_value = [actor, target]
    assert users.lock_users(session, 19, 4, 19) == {4: actor, 19: target}
    statement = session.scalars.call_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "ORDER BY users.id FOR UPDATE" in str(compiled)
    assert compiled.params == {"id_1": [4, 19]}
    assert statement.get_execution_options()["populate_existing"]


def test_user_protection_queries_only_other_active_admin_and_active_assigned_tickets():
    session = Mock(spec=Session)
    session.scalar.return_value = 13
    assert users.active_admin_id(session, exclude_id=5) == 13
    admin = session.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "users.is_active AND users.id !=" in str(admin)
    assert "FOR UPDATE" not in str(admin)
    assert admin.params == {"role_1": UserRole.ADMIN, "id_1": 5, "param_1": 1}
    session.execute.return_value.scalar_one.return_value = True
    assert users.has_active_tickets(session, 5) is True
    tickets = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "SELECT EXISTS" in str(tickets) and "tickets.assigned_agent_id =" in str(tickets)
    assert tickets.params == {
        "assigned_agent_id_1": 5,
        "status_1": [TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING_REQUESTER],
    }


def test_page_and_filtered_total_share_a_statement_and_keep_total_if_empty():
    session = Mock(spec=Session)
    filters = UserFilters(page=7, page_size=3, role=UserRole.AGENT, is_active=False, sort_by="name")
    session.execute.return_value.mappings.return_value.all.return_value = [
        {"total_items": 3, "id": None},
    ]
    assert users.list_public_users(session, filters) == (3, [])
    compiled = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert sql.count("users.role =") == sql.count("users.is_active IS false") == 2
    assert "LEFT OUTER JOIN" in sql and "SELECT count(*) AS total_items" in sql
    assert "ORDER BY users.name DESC, users.id DESC" in sql
    assert "ORDER BY anon_2.name DESC, anon_2.id DESC" in sql
    assert "password_hash" not in sql and "token_version" not in sql
    assert sorted(value for value in compiled.params.values() if type(value) is int) == [3, 18]
    row = {"total_items": 1, "id": 7, "name": "Pessoa"}
    session.execute.return_value.mappings.return_value.all.return_value = [row]
    assert users.list_public_users(session, UserFilters(sort_by="id", sort_order="asc")) == (
        1,
        [row],
    )
    unique_sort = str(session.execute.call_args.args[0])
    assert "ORDER BY users.id ASC," not in unique_sort and "ORDER BY users.id ASC" in unique_sort
    assert session.execute.call_count == 2


def test_user_detail_projects_public_columns_and_creation_flushes():
    session = Mock(spec=Session)
    row = {"id": 8}
    session.execute.return_value.mappings.return_value.one_or_none.return_value = row
    assert users.get_public_user(session, 8) is row
    query = str(session.execute.call_args.args[0])
    assert all(
        not any(marker in column for marker in ("password_hash", "token_version", "deactivated_at"))
        for column in query.split()
    )
    session.scalar.side_effect = [8, None]
    assert users.user_exists(session, 8) and not users.user_exists(session, 9)
    user = users.add_user(
        session,
        name="Pessoa Exemplo",
        email="abc@example.com",
        password_hash="hash",
        role=UserRole.ADMIN,
    )
    session.add.assert_called_once_with(user)
    session.flush.assert_called_once_with()
    session.commit.assert_not_called()


def test_user_update_increments_version_in_sql_and_uses_one_timestamp():
    session = Mock(spec=Session)
    updated = User(id=7)
    session.execute.return_value.scalar_one.return_value = updated
    assert users.update_user(session, 7, {"is_active": False}, revoke_token=True) is updated
    sql = str(session.execute.call_args.args[0])
    update = sql.split("RETURNING")[0]
    assert "token_version=(users.token_version +" in update
    assert "deactivated_at=greatest(statement_timestamp(), users.updated_at)" in update
    assert "updated_at=greatest(statement_timestamp(), users.updated_at)" in update
    users.update_user(session, 7, {"is_active": True}, revoke_token=False)
    query = session.execute.call_args.args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    assert compiled.params["deactivated_at"] is None
    assert "token_version=" not in str(compiled).split("RETURNING")[0]
    assert query.get_execution_options()["populate_existing"]
    session.commit.assert_not_called()
