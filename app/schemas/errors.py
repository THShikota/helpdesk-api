from pydantic import BaseModel


class ErrorDetail(BaseModel):
    field: str
    code: str
    message: str


class ErrorContent(BaseModel):
    code: str
    message: str
    request_id: str
    details: list[ErrorDetail] | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorContent
