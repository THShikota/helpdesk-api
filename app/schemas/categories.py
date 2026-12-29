from typing import Annotated, Literal, Self, TypedDict

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    model_validator,
    with_config,
)

from app.domain.categories import category_name, category_text
from app.schemas.common import MAX_BIGINT_ID, QueryBool, StrictInput, UTCInstant
from app.schemas.pagination import PageFilters, Pagination

CategoryName = Annotated[str, Field(min_length=2, max_length=80), AfterValidator(category_name)]
CategoryDescription = Annotated[str, Field(max_length=500), AfterValidator(category_text)]


class CategoryCreate(StrictInput):
    name: CategoryName
    description: CategoryDescription | None = None


@with_config(ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True))
class CategoryFields(TypedDict, total=False):
    name: CategoryName
    description: CategoryDescription | None


class CategoryPatch(RootModel[CategoryFields]):
    model_config = ConfigDict(json_schema_extra={"minProperties": 1})

    @model_validator(mode="after")
    def require_fields(self) -> Self:
        if not self.root:
            raise ValueError("Informe ao menos um campo.")
        return self


class CategoryActivationPatch(StrictInput):
    is_active: bool


class CategoryFilters(PageFilters):
    sort_by: Literal["created_at", "id", "name"] = "created_at"
    is_active: QueryBool | None = None


class CategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Annotated[int, Field(ge=1, le=MAX_BIGINT_ID)]
    name: CategoryName
    description: CategoryDescription | None
    is_active: bool
    created_at: UTCInstant
    updated_at: UTCInstant


class CategoriesPage(BaseModel):
    items: list[CategoryResponse]
    pagination: Pagination
