"""仅属于 HTTP 边界的请求/响应结构；商品主体复用领域契约。"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.contracts import BatchStatus, ImageTextLanguage, ProductDraft, ValidationIssue
from app.product_sources.contracts import ProductSourceKind


class BatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    platform: str = Field(default="amazon", pattern=r"^[a-z0-9_-]+$")
    marketplace: str = Field(default="us", pattern=r"^[a-z0-9_-]+$")
    language: str = Field(default="en-US", min_length=2, max_length=20)
    template_key: str = Field(default="amazon-us-v1", pattern=r"^[a-z0-9_-]+$")


class BatchSummary(BaseModel):
    id: UUID
    name: str
    status: BatchStatus
    product_count: int = 0
    sku_count: int = 0
    platform: str = "amazon"
    marketplace: str = "us"
    language: str = "en-US"
    template_key: str = "amazon-us-v1"
    image_text_language: ImageTextLanguage = ImageTextLanguage.EN


class BatchDetail(BatchSummary):
    products: list[ProductDraft] = Field(default_factory=list)


class ProductPatch(BaseModel):
    version: int = Field(ge=1)
    draft: ProductDraft


class BulkUpdateRequest(BaseModel):
    product_ids: list[UUID]
    fields: dict[str, str | int | float | None]


class ValidationResponse(BaseModel):
    valid: bool
    product_count: int
    sku_count: int
    import_ready_count: int
    issues: list[ValidationIssue]


class MessageResponse(BaseModel):
    message: str


class BatchRunRequest(BaseModel):
    image_text_language: ImageTextLanguage


class SingleImageRetryRequest(BaseModel):
    slot: str | None = Field(default=None, max_length=80)


class ManagedFileResponse(BaseModel):
    id: UUID
    kind: str
    slot: str | None = None
    filename: str
    mime_type: str
    url: str
    public_url: str | None = None
    public_verified: bool = False


class SingleImageJobResponse(BaseModel):
    id: UUID
    status: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    product_source: ProductSourceKind
    image_text_language: ImageTextLanguage
    product_title: str | None = None
    product_name: str | None = None
    product_info: str | None = None
    upload_to_oss: bool
    stage_snapshot: dict = Field(default_factory=dict)
    result: dict = Field(default_factory=dict)
    retry_count: int = 0
    next_retry_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    files: list[ManagedFileResponse] = Field(default_factory=list)
