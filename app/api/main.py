"""FastAPI 应用入口。"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.settings import get_settings
from app.worker.actors import recover_stale_jobs


settings = get_settings()
app = FastAPI(title=settings.app_name, version="1.0.0", openapi_url="/api/v1/openapi.json")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)


@app.on_event("startup")
def recover_jobs_on_startup() -> None:
    """API 启动后以 PostgreSQL 为准重建可能丢失的排队消息。"""

    recover_stale_jobs.send()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
