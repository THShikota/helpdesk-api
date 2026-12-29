from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict

MAX_BIGINT_ID = 2**63 - 1


def positive_decimal(value: object) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        if len(digits) <= 19:
            return int(digits or "0")
    raise ValueError("Informe um inteiro decimal positivo.")


def _query_bool(value: object) -> bool:
    if value == "true" or value is True:
        return True
    if value == "false" or value is False:
        return False
    raise ValueError("Informe true ou false.")


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


DecimalInput = Annotated[int, BeforeValidator(positive_decimal)]
QueryBool = Annotated[bool, BeforeValidator(_query_bool)]
UTCInstant = Annotated[AwareDatetime, AfterValidator(_as_utc)]


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
