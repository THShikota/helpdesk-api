from typing import Literal, Self

from pydantic import BaseModel, Field

from app.schemas.common import DecimalInput, StrictInput


class PageFilters(StrictInput):
    page: DecimalInput = Field(default=1, ge=1, le=2**31 - 1)
    page_size: DecimalInput = Field(default=20, ge=1, le=100)
    sort_order: Literal["asc", "desc"] = "desc"


class Pagination(BaseModel):
    page: int
    page_size: int
    total_items: int
    total_pages: int
    has_next: bool
    has_previous: bool

    @classmethod
    def from_total(cls, filters: PageFilters, total: int) -> Self:
        pages = (total + filters.page_size - 1) // filters.page_size
        return cls(
            page=filters.page,
            page_size=filters.page_size,
            total_items=total,
            total_pages=pages,
            has_next=filters.page < pages,
            has_previous=filters.page > 1 and pages > 0,
        )
