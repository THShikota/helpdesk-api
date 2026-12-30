import re
from datetime import datetime
from typing import Annotated, Literal, NotRequired, Self, TypedDict

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    RootModel,
    StringConstraints,
    model_validator,
    with_config,
)

from app.domain.enums import TicketPriority, TicketStatus
from app.domain.text import UNICODE_WHITE_SPACE, database_text, nonblank_text
from app.schemas.common import MAX_BIGINT_ID, DecimalInput, QueryBool, StrictInput, UTCInstant
from app.schemas.pagination import PageFilters, Pagination

Title = Annotated[str, Field(min_length=5, max_length=150), AfterValidator(nonblank_text)]
Description = Annotated[str, Field(min_length=10, max_length=5000), AfterValidator(nonblank_text)]
ResourceId = Annotated[int, Field(ge=1, le=MAX_BIGINT_ID)]
QueryId = Annotated[DecimalInput, Field(ge=1, le=MAX_BIGINT_ID)]
PriorityInput = Annotated[TicketPriority, Field(strict=False)]
StatusInput = Annotated[TicketStatus, Field(strict=False)]

_QUERY_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _parse_instant(value: object) -> datetime:
    if not isinstance(value, str) or _QUERY_INSTANT.fullmatch(value) is None:
        raise ValueError("Informe um instante ISO 8601 com fuso horário.")
    return datetime.fromisoformat(value)


def _trim_text(value: object) -> object:
    return value.strip(UNICODE_WHITE_SPACE) if isinstance(value, str) else value


Reason = Annotated[
    str,
    StringConstraints(min_length=10, max_length=1000),
    BeforeValidator(_trim_text),
    AfterValidator(database_text),
]


QueryInstant = Annotated[AwareDatetime, BeforeValidator(_parse_instant)]
Search = Annotated[
    str,
    StringConstraints(min_length=1, max_length=150),
    BeforeValidator(_trim_text),
    AfterValidator(database_text),
]


class TicketCreate(StrictInput):
    title: Title
    description: Description
    category_id: ResourceId
    priority: PriorityInput


@with_config(ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True))
class TicketFields(TypedDict, total=False):
    title: Title
    description: Description
    category_id: ResourceId


class TicketPatch(RootModel[TicketFields]):
    model_config = ConfigDict(json_schema_extra={"minProperties": 1})

    @model_validator(mode="after")
    def require_fields(self) -> Self:
        if not self.root:
            raise ValueError("Informe ao menos um campo.")
        return self


class AssignSelf(StrictInput):
    pass


class AssignAgent(StrictInput):
    agent_id: ResourceId


class ReassignAgent(AssignAgent):
    reason: Reason


class ChangePriority(StrictInput):
    priority: PriorityInput


@with_config(ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True))
class TransitionFields(TypedDict):
    target_status: StatusInput
    resolution_description: NotRequired[
        Annotated[Description, Field(description="Obrigatória e exclusiva para RESOLVED.")]
    ]
    reason: NotRequired[
        Annotated[Reason, Field(description="Obrigatória no cancelamento ou na reabertura.")]
    ]
    agent_id: NotRequired[
        Annotated[
            ResourceId, Field(description="Exclusivo de Admin ao reabrir com vínculo inelegível.")
        ]
    ]


class TicketTransition(RootModel[TransitionFields]):
    model_config = ConfigDict(
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"target_status": {"const": "RESOLVED"}}},
                    "then": {"required": ["resolution_description"]},
                    "else": {"not": {"required": ["resolution_description"]}},
                },
                {
                    "if": {"properties": {"target_status": {"const": "CANCELED"}}},
                    "then": {"required": ["reason"]},
                },
                {
                    "if": {"properties": {"target_status": {"enum": ["CANCELED", "IN_PROGRESS"]}}},
                    "else": {"not": {"required": ["reason"]}},
                },
                {
                    "if": {"properties": {"target_status": {"const": "IN_PROGRESS"}}},
                    "else": {"not": {"required": ["agent_id"]}},
                },
            ]
        }
    )


class TicketFilters(PageFilters):
    status: StatusInput | None = None
    priority: PriorityInput | None = None
    category_id: QueryId | None = None
    requester_id: QueryId | None = None
    assigned_agent_id: QueryId | None = None
    unassigned: QueryBool | None = None
    created_from: QueryInstant | None = None
    created_to: QueryInstant | None = None
    search: Search | None = None
    sort_by: Literal["created_at", "id", "status", "priority"] = "created_at"

    @model_validator(mode="after")
    def validate_combinations(self) -> Self:
        if self.unassigned and self.assigned_agent_id is not None:
            raise ValueError("Informe somente um dos filtros de responsável.")
        if (
            self.created_from is not None
            and self.created_to is not None
            and self.created_from >= self.created_to
        ):
            raise ValueError("O início deve preceder o fim.")
        return self


class ResourceReference(BaseModel):
    id: ResourceId
    name: str


class TicketResponse(BaseModel):
    id: ResourceId
    title: Title
    description: Description
    status: TicketStatus
    priority: TicketPriority
    requester: ResourceReference
    assigned_agent: ResourceReference | None
    category: ResourceReference
    resolution_description: str | None
    created_at: UTCInstant
    updated_at: UTCInstant
    resolved_at: UTCInstant | None
    closed_at: UTCInstant | None
    canceled_at: UTCInstant | None


class TicketsPage(BaseModel):
    items: list[TicketResponse]
    pagination: Pagination
