from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.health import router as health_router
from app.api.v1.router import router as versioned_router
from app.core.config import Settings
from app.core.exceptions import register_handlers
from app.core.http import CORSPolicyMiddleware, HTTPPolicyMiddleware, RequestContextMiddleware
from app.core.logging import create_request_logger
from app.db.readiness import Readiness
from app.db.session import Database


def create_app(
    settings: Settings | None = None, *, database_probe: Callable[[float], bool] | None = None
) -> FastAPI:
    configuration = settings if settings is not None else Settings()
    database = Database(configuration)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            database.dispose()

    application = FastAPI(
        title=configuration.app_name,
        version=configuration.app_version,
        description="API REST de suporte técnico interno. Fundação e rotas operacionais.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
        debug=False,
        redirect_slashes=False,
    )
    application.state.settings = configuration
    application.state.database = database
    application.state.readiness = Readiness(
        database_probe if database_probe is not None else database.ping,
        configuration.readiness_timeout_seconds,
    )
    register_handlers(application)
    application.include_router(health_router)
    application.include_router(versioned_router, prefix=configuration.api_prefix)
    application.add_middleware(
        HTTPPolicyMiddleware,
        routes=application.routes,
        body_limit=configuration.request_body_limit_bytes,
    )
    if configuration.cors_origins:
        application.add_middleware(
            CORSPolicyMiddleware,
            allow_origins=configuration.cors_origins,
            allow_methods=["GET", "POST", "PATCH"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
            expose_headers=["X-Request-ID", "Retry-After", "Location"],
        )
    application.add_middleware(
        RequestContextMiddleware,
        settings=configuration,
        logger=create_request_logger(configuration),
    )
    return application


app = create_app()
