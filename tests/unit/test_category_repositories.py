from unittest.mock import Mock

from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.models import Category
from app.repositories import categories
from app.schemas.categories import CategoryFilters


def test_category_detail_projects_public_fields_and_applies_visibility_in_sql():
    session = Mock(spec=Session)
    row = {"id": 5}
    session.execute.return_value.mappings.return_value.one_or_none.return_value = row
    for include_inactive in (True, False):
        assert categories.get_public_category(session, 5, include_inactive=include_inactive) is row
        compiled = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
        assert compiled.params == {"id_1": 5}
        sql = str(compiled)
        assert ("categories.is_active IS true" in sql) is not include_inactive
        assert "deactivated_at" not in sql
    session.scalar.side_effect = [5, None]
    assert categories.category_exists(session, 5)
    assert not categories.category_exists(session, 6)


def test_category_count_and_page_apply_the_same_filters_in_one_statement():
    session = Mock(spec=Session)
    rows = session.execute.return_value.mappings.return_value.all
    rows.return_value = [{"id": None, "total_items": 0}]
    filters = CategoryFilters(
        page=6, page_size=3, is_active=False, sort_by="name", sort_order="asc"
    )
    assert categories.list_public_categories(session, filters, include_inactive=False) == (0, [])
    session.execute.assert_called_once()
    compiled = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert sql.count("categories.is_active IS true AND categories.is_active IS false") == 2
    assert "LEFT OUTER JOIN" in sql and "SELECT count(*) AS total_items" in sql
    assert "ORDER BY categories.name ASC, categories.id ASC" in sql
    assert sorted(compiled.params.values()) == [3, 15]
    assert "deactivated_at" not in sql
    rows.return_value = [{"id": None, "total_items": 2}]
    assert categories.list_public_categories(session, filters, include_inactive=True) == (2, [])
    sql = str(session.execute.call_args.args[0])
    assert sql.count("categories.is_active IS false") == 2
    assert "categories.is_active IS true" not in sql


def test_category_lock_refreshes_the_row_and_creation_flushes_without_commit():
    session = Mock(spec=Session)
    category = Category(id=5)
    session.scalar.return_value = category
    assert categories.lock_category(session, 5) is category
    statement = session.scalar.call_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert str(compiled).endswith("FOR UPDATE")
    assert compiled.params == {"id_1": 5}
    assert statement.get_execution_options()["populate_existing"]
    new = categories.add_category(session, name="Rede", description=None)
    assert new.name == "Rede"
    session.add.assert_called_once_with(new)
    session.flush.assert_called_once_with()
    session.commit.assert_not_called()


def test_category_updates_use_one_timestamp_and_touch_only_category_fields():
    session = Mock(spec=Session)
    category = Category(id=5)
    session.execute.return_value.scalar_one.return_value = category
    assert categories.update_category(session, 5, {"description": None}) is category
    statement = session.execute.call_args.args[0]
    sql = str(statement).split("RETURNING")[0]
    assert "UPDATE categories SET description=" in sql
    assert "updated_at=greatest(statement_timestamp(), categories.updated_at)" in sql
    assert "is_active" not in sql
    assert statement.get_execution_options()["populate_existing"]
    for active in (False, True):
        assert categories.change_activation(session, 5, is_active=active) is category
        statement = session.execute.call_args.args[0]
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled).split("RETURNING")[0]
        assert compiled.params["is_active"] is active
        assert sql.startswith("UPDATE categories SET is_active=")
        assert "tickets" not in sql and "DELETE" not in sql
        if active:
            assert compiled.params["deactivated_at"] is None
        else:
            assert "deactivated_at=greatest(statement_timestamp(), categories.updated_at)" in sql
    session.commit.assert_not_called()
