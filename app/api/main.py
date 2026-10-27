"""FastAPI 应用入口。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.artifact_routes import router as artifact_router
from app.api.batch_list_routes import router as batch_list_router
from app.api.batch_routes import router as batch_router
from app.api.batch_workflow_routes import router as batch_workflow_router
from app.api.import_routes import router as import_router
from app.api.product_routes import router as product_router
from app.api.single_image_routes import router as single_image_router
from app.settings import get_settings
from app.worker.actors import recover_stale_jobs



@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """启动时以 PostgreSQL 为准重建可能丢失的排队消息。"""

    recover_stale_jobs.send()
    yield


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
