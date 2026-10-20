"""服务端配置入口；敏感值只从环境变量读取，不进入 API 模型。"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "商品工作台 API"
    app_env: str = "development"
    database_url: str = "postgresql+psycopg://crawler:crawler@localhost:5432/crawler"
    redis_url: str = "redis://localhost:6379/0"
    storage_root: Path = Path("storage")
    cors_origins: str = "http://localhost:5173"
    max_batch_products: int = 20
    max_product_images: int = 50
    worker_concurrency: int = 2
    max_upload_bytes: int = 100 * 1024 * 1024
    max_image_pixels: int = 40_000_000
    vision_concurrency: int = 2
    image_generation_concurrency: int = Field(default=1, ge=1, le=32)
    image_generation_timeout: int = Field(default=120, ge=15, le=900)
    image_circuit_failure_threshold: int = Field(default=3, ge=1, le=20)
    image_circuit_cooldown_seconds: int = Field(default=60, ge=5, le=3600)
    vision_slot_ttl_seconds: int = 300
    max_rate_limit_retries: int = 12
    max_vision_transient_retries: int = Field(default=2, ge=0, le=5)

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
