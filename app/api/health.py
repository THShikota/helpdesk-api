from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException

from app.db.readiness import Readiness
from app.schemas.errors import ErrorEnvelope
from app.schemas.health import LivenessResponse, ReadinessResponse


async def validate_no_input(request: Request) -> None:
    errors = []
    if request.query_params:
        errors.append({"loc": ("query",), "type": "unexpected"})
    if await request.body():
        errors.append({"loc": ("body",), "type": "unexpected"})
    if errors:
        raise RequestValidationError(errors)


router = APIRouter(prefix="/health", tags=["Operação"], dependencies=[Depends(validate_no_input)])


@router.get("/live", summary="Verificar o processo da API")
async def liveness() -> LivenessResponse:
    return LivenessResponse()


@router.get(
    "/ready",
    summary="Verificar a disponibilidade da API e do banco",
    responses={
        503: {"model": ErrorEnvelope, "description": "Serviço temporariamente indisponível."}
    },
)
async def readiness(request: Request) -> ReadinessResponse:
    readiness_check: Readiness = request.app.state.readiness
    if not await readiness_check.check():
        raise HTTPException(status_code=503)
    return ReadinessResponse()
