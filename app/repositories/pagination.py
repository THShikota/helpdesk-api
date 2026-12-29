from collections.abc import Sequence
from typing import Any

from sqlalchemy import RowMapping, Select, asc, desc, func, select, true
from sqlalchemy.orm import Session

from app.schemas.pagination import PageFilters


def fetch_page(
    session: Session, records: Select[Any], filters: PageFilters, sort_by: str
) -> tuple[int, Sequence[RowMapping]]:
    sort_names = (sort_by,) if sort_by == "id" else (sort_by, "id")
    order = asc if filters.sort_order == "asc" else desc
    page = (
        records.order_by(*(order(records.selected_columns[name]) for name in sort_names))
        .offset((filters.page - 1) * filters.page_size)
        .limit(filters.page_size)
        .subquery()
    )
    total = records.with_only_columns(
        func.count().label("total_items"), maintain_column_froms=True
    ).subquery()
    # Uma instrução mantém página e total no mesmo snapshot, inclusive quando vazia.
    query = (
        select(total.c.total_items, *page.c)
        .select_from(total.outerjoin(page, true()))
        .order_by(*(order(page.c[name]) for name in sort_names))
    )
    rows = session.execute(query).mappings().all()
    return rows[0]["total_items"], [row for row in rows if row["id"] is not None]
