"""仅属于 HTTP 边界的请求/响应结构；商品主体复用领域契约。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.contracts import BatchStatus, ImageTextLanguage, ProductDraft, ValidationIssue
from app.product_sources.contracts import ProductSourceKind
from app.domain.pricing import PricingSettings


class BatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    product_source: ProductSourceKind = ProductSourceKind.AMAZON
    image_text_language: ImageTextLanguage = ImageTextLanguage.EN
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
    product_source: ProductSourceKind = ProductSourceKind.AMAZON
    image_text_language: ImageTextLanguage = ImageTextLanguage.EN


class BatchDetail(BatchSummary):
    products: list[ProductDraft] = Field(default_factory=list)


class PlatformTemplateResponse(BaseModel):
    key: str
    label: str
    platform: str
    marketplace: str
    language: str
    rules_summary: str
    form_profile: str
    title_label: str
    title_min_length: int
    title_max_length: int
    title_language: str
    spec_format: str
    spec_required: bool
    max_spec_dimensions: int = 3
    image_profile: str
    export_profile: str


class ProductPatch(BaseModel):
    version: int = Field(ge=1)
    draft: ProductDraft


class ProductPricingRequest(BaseModel):
    settings: PricingSettings | None = None
    dimensions_mm: tuple[
        Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)],
        Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)],
        Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)],
    ]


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
    """保留空请求体，批次配置在创建时确定并在运行期间保持不变。"""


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


class GeneratedImageResponse(BaseModel):
    id: UUID
    product_id: UUID
    filename: str
    slot: str
    order: int
    usage: str
    label: str
    expected_count: int
    strategy_version: str
    status: Literal["generated", "uploaded"]
    preview_url: str
    download_url: str
    copy_url: str
    address_type: Literal["local", "public"]


class GeneratedImageSlotResponse(BaseModel):
    slot: str
    order: int
    label: str
    usage: str
    width: int
    height: int
    task_status: str = "pending"
    error_message: str | None = None
    attempt: int = 0
    manual_retry: bool = False
    progress: dict | None = None
    subject_review: dict | None = None


class GeneratedImageProductResponse(BaseModel):
    product_id: UUID
    expected_count: int
    strategy_version: str
    slots: list[GeneratedImageSlotResponse] = Field(default_factory=list)
    images: list[GeneratedImageResponse] = Field(default_factory=list)


class GeneratedImagesResponse(BaseModel):
    products: list[GeneratedImageProductResponse] = Field(default_factory=list)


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
