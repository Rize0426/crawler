"""FastAPI 应用入口。"""

from collections.abc import AsyncIterator
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.artifact_routes import router as artifact_router
from app.api.batch_list_routes import router as batch_list_router
from app.api.batch_routes import router as batch_router
from app.api.batch_workflow_routes import router as batch_workflow_router
from app.api.import_routes import router as import_router
from app.api.product_routes import router as product_router
from app.api.single_image_routes import router as single_image_router
from app.api.operations import dependency_readiness, recovery_watchdog
from app.settings import get_settings
from app.worker.actors import recover_stale_jobs



@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Keep recovery running even if Redis loses all scheduled messages."""

    stop = asyncio.Event()
    _app.state.recovery = {"last_attempt_at": None, "last_success_at": None, "error": None}
    task = asyncio.create_task(recovery_watchdog(recover_stale_jobs.fn, _app.state.recovery, stop))
    try:
        yield
    finally:
        stop.set()
        await task


settings = get_settings()
app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    openapi_url="/api/v1/openapi.json",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(batch_router)
app.include_router(batch_list_router)
app.include_router(product_router)
app.include_router(import_router)
app.include_router(batch_workflow_router)
app.include_router(artifact_router)
app.include_router(single_image_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready", response_class=JSONResponse)
def ready(request: Request) -> JSONResponse:
    checks = dependency_readiness()
    healthy = all(checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ready" if healthy else "unavailable", "checks": checks,
            "recovery": dict(getattr(request.app.state, "recovery", {})),
        },
    )
