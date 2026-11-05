"""网页工作台的唯一业务契约。

该模块不依赖数据库或 Web 框架，因此 importer、worker 和 API 可以共享同一套
校验规则。任何输入格式都必须先转换成 ``ProductDraft``，再进入后续流水线。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
import re
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    """统一生成带时区时间，避免数据库和前端对本地时区产生歧义。"""

    return datetime.now(timezone.utc)


class BatchStatus(StrEnum):
    DRAFT = "draft"
    PARSING = "parsing"
    READY = "ready"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    COMPLETED_WITH_BLOCKERS = "completed_with_blockers"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProductStatus(StrEnum):
    DRAFT = "draft"
    READY = "ready"
    QUEUED = "queued"
    COLLECTING = "collecting"
    RANKING = "ranking"
    GENERATING_COPY = "generating_copy"
    GENERATING_IMAGES = "generating_images"
    UPLOADING_ASSETS = "uploading_assets"
    EXPORTING = "exporting"
    COMPLETED = "completed"
    COMPLETED_WITH_BLOCKERS = "completed_with_blockers"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FieldSource(StrEnum):
    MANUAL = "manual"
    STRUCTURED_FILE = "structured_file"
    TXT = "txt"
    LLM = "llm"
    VISION = "vision"
    DEFAULT = "default"


class ImageTextLanguage(StrEnum):
    """生成图片中可见文案的受控语言。"""

    ZH_CN = "zh-CN"
    EN = "en"


class AssetRole(StrEnum):
    MAIN = "main"
    GENERATED_MAIN_PLAIN = "generated_main_plain"
    GENERATED_MAIN_TEXT = "generated_main_text"
    DETAIL = "detail"
    SPEC_1_IMAGE = "spec_1_image"
    SPEC_2_IMAGE = "spec_2_image"
    SPEC_3_IMAGE = "spec_3_image"
    STYLE_REFERENCE = "style_reference"
    OTHER = "other"
    SKU = "sku"
    # 旧角色只用于读取历史快照；模型序列化后统一收敛到稳定角色集合。
    CUTOUT = "other"
    FRONT = "other"
    SIDE = "other"
    BACK = "other"
    ANGLE = "other"
    PACKAGE = "other"
    FEATURE = "detail"
    SCENE = "detail"


class IssueLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class StepName(StrEnum):
    VALIDATE_INPUT = "validate_input"
    COLLECT_CANDIDATES = "collect_candidates"
    RANK_CANDIDATES = "rank_candidates"
    GENERATE_COPY = "generate_copy"
    GENERATE_IMAGES = "generate_images"
    UPLOAD_ASSETS = "upload_assets"
    EXPORT_PRODUCT = "export_product"


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


T = TypeVar("T")


class SourceField(BaseModel, Generic[T]):
    """携带字段值及证据链，防止自动结果静默覆盖人工输入。"""

    value: T | None = None
    source: FieldSource = FieldSource.DEFAULT
    source_file: str | None = None
    confidence: float = Field(default=1.0, ge=0, le=1)
    confirmed: bool = False
    warnings: list[str] = Field(default_factory=list)


class InputAsset(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    role: AssetRole = AssetRole.OTHER
    path: str
    filename: str
    mime_type: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    sku_id: UUID | None = None
    sku_labels: list[str] = Field(default_factory=list)
    position: int = Field(default=0, ge=0)
    processing_requirements: list[str] = Field(default_factory=list)
    valid: bool = True
    warnings: list[str] = Field(default_factory=list)
    # 上传阶段回填的公网地址，供 Excel 与前端直接复用同一资产结果。
    public_url: str | None = None
    public_verified: bool = False
    white_background: bool = False
    origin: str = "upload"
    slot: str | None = None

    @field_validator("role", mode="before")
    @classmethod
    def normalize_legacy_role(cls, value: Any) -> Any:
        """把历史图片角色迁移到网页公开的六种稳定角色。"""

        raw = value.value if isinstance(value, AssetRole) else str(value or "other")
        if raw in {"feature", "scene"}:
            return AssetRole.DETAIL
        if raw in {"cutout", "front", "side", "back", "angle", "package"}:
            return AssetRole.OTHER
        return raw


class SkuDraft(BaseModel):
    """一个 SKU 对应最终 Excel 一行；空 SKU 仍只保留一行草稿。"""

    id: UUID = Field(default_factory=uuid4)
    sku: SourceField[str] = Field(default_factory=SourceField[str])
    # 妙手模板中的“SKU规格名称”和“规格1”是两个独立列；旧模板可忽略此字段。
    sku_spec_name: SourceField[str] = Field(default_factory=SourceField[str])
    spec_1: SourceField[str] = Field(default_factory=SourceField[str])
    spec_2: SourceField[str] = Field(default_factory=SourceField[str])
    spec_3: SourceField[str] = Field(default_factory=SourceField[str])
    spec_image: SourceField[str] = Field(default_factory=SourceField[str])
    price: SourceField[float] = Field(default_factory=SourceField[float])
    stock: SourceField[int] = Field(default_factory=SourceField[int])
    image: SourceField[str] = Field(default_factory=SourceField[str])
    upload_sku_image: bool = False


class ListingDraft(BaseModel):
    english_title: SourceField[str] = Field(default_factory=SourceField[str])
    bullet_points: list[SourceField[str]] = Field(
        default_factory=lambda: [SourceField[str]() for _ in range(5)], min_length=5, max_length=5
    )
    description: SourceField[str] = Field(default_factory=SourceField[str])
    search_terms: SourceField[str] = Field(default_factory=SourceField[str])
    raw_text: str = ""
    source_lines: dict[str, list[int]] = Field(default_factory=dict)


class ProductDraft(BaseModel):
    """商品/SPU 级标准输入；所有导入方式必须生成此结构。"""

    model_config = ConfigDict(validate_assignment=True)

    id: UUID = Field(default_factory=uuid4)
    batch_id: UUID | None = None
    version: int = Field(default=1, ge=1)
    status: ProductStatus = ProductStatus.DRAFT
    title: SourceField[str] = Field(default_factory=SourceField[str])
    main_image_title: SourceField[str] = Field(default_factory=SourceField[str])
    main_image_subtitle: SourceField[str] = Field(
        default_factory=lambda: SourceField[str](value="创意按压摆件"),
    )
    material: SourceField[str] = Field(default_factory=lambda: SourceField[str](value="PLA"))
    core_keyword: SourceField[str] = Field(default_factory=SourceField[str])
    spu: SourceField[str] = Field(default_factory=SourceField[str])
    category_id: SourceField[str] = Field(default_factory=SourceField[str])
    brand_id: SourceField[str] = Field(default_factory=SourceField[str])
    dangerous_goods_code: SourceField[int] = Field(default_factory=SourceField[int])
    weight: SourceField[float] = Field(default_factory=SourceField[float])
    product_length: SourceField[float] = Field(default_factory=SourceField[float])
    product_width: SourceField[float] = Field(default_factory=SourceField[float])
    product_height: SourceField[float] = Field(default_factory=SourceField[float])
    # 商品组成色属于同一 SKU 的固定外观，不参与 SKU/规格变体展开。
    component_colors: list[str] = Field(default_factory=list)
    component_colors_source: Literal["default", "manual", "extracted", "sku_spec_name"] = "default"
    size_template_id: SourceField[str] = Field(default_factory=SourceField[str])
    listing: ListingDraft = Field(default_factory=ListingDraft)
    # 视觉模型从商品 TXT 提取的通用表单字段，保留原始结构供审计和导出适配。
    form_data: dict[str, Any] = Field(default_factory=dict)
    assets: list[InputAsset] = Field(default_factory=list)
    skus: list[SkuDraft] = Field(default_factory=lambda: [SkuDraft()])
    conflicts: list[str] = Field(default_factory=list)
    last_error: str | None = None
    stage_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    measurement_schema_version: str = "mm-v1"
    generation_snapshot: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def migrate_main_image_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        value = dict(value)
        form = value.get("form_data") or {}
        for field, legacy_key in (("main_image_title", "product_name"), ("material", "material")):
            if field not in value and isinstance(form, dict) and form.get(legacy_key):
                text = str(form[legacy_key])
                # Older processing drafts stored the generated 3D prefix as product_name.
                if field == "main_image_title" and form.get("product_processing_profile") == "miaoshou-v1":
                    text = re.sub(r"^3\s*d\s*打印\s*", "", text, count=1, flags=re.I)
                value[field] = {"value": text, "source": "structured_file"}
        return value

    @field_validator("skus")
    @classmethod
    def require_one_draft_row(cls, value: list[SkuDraft]) -> list[SkuDraft]:
        if not value:
            return [SkuDraft()]
        return value

    @model_validator(mode="after")
    def refresh_processing_price(self) -> "ProductDraft":
        """Processing prices are derived facts, including when reading old snapshots."""
        overseas = self.form_data.get("publication_template") == "miaoshou-crossborder-v1"
        if overseas and self.weight.value is None and self.weight.source != FieldSource.MANUAL:
            self.weight = SourceField[float](value=1.0, source=FieldSource.DEFAULT)
        from app.domain.pricing import calculate_product_pricing, uses_formula_pricing

        if not uses_formula_pricing(self.form_data, self.skus):
            self.form_data.pop("pricing", None)
            return self

        settings = dict(self.form_data.get("pricing_settings") or {})
        if overseas:
            settings["mode"] = "overseas"
            settings.setdefault("currency", "CNY")
        pricing = calculate_product_pricing((
            self.product_length.value, self.product_width.value, self.product_height.value,
        ), settings)
        if pricing is None:
            self.form_data.pop("pricing", None)
        else:
            self.form_data["pricing"] = pricing.model_dump()
        for sku in self.skus:
            sku.price = SourceField[float](
                value=float(pricing.final_price) if pricing else None,
                source=FieldSource.DEFAULT, source_file="product_processing",
            )
        return self

    @model_validator(mode="after")
    def require_one_image_per_sku_slot(self) -> "ProductDraft":
        """已关联 SKU 的图片槽位必须唯一，未关联图片保留给人工复核。"""

        slotted_roles = {
            AssetRole.SKU,
            AssetRole.SPEC_1_IMAGE,
            AssetRole.SPEC_2_IMAGE,
            AssetRole.SPEC_3_IMAGE,
        }
        occupied: set[tuple[UUID, AssetRole]] = set()
        for asset in self.assets:
            if asset.sku_id is None or asset.role not in slotted_roles:
                continue
            slot = (asset.sku_id, asset.role)
            if slot in occupied:
                raise ValueError(f"每个 SKU 的 {asset.role.value} 槽位只能选择一张图片")
            occupied.add(slot)
        return self


class ValidationIssue(BaseModel):
    level: IssueLevel
    code: str
    message: str
    product_id: UUID | None = None
    spu: str | None = None
    sku: str | None = None
    field: str | None = None
    excel_row: int | None = None


class Artifact(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    batch_id: UUID | None = None
    product_id: UUID | None = None
    kind: str
    path: str
    sha256: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class PipelineStep(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    product_id: UUID
    name: StepName
    status: StepStatus = StepStatus.PENDING
    attempt: int = 0
    idempotency_key: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None


class Batch(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    name: str = Field(min_length=1, max_length=120)
    status: BatchStatus = BatchStatus.DRAFT
    products: list[ProductDraft] = Field(default_factory=list, max_length=20)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def bind_products(self) -> "Batch":
        for product in self.products:
            product.batch_id = self.id
        return self

    @property
    def product_count(self) -> int:
        return len(self.products)

    @property
    def sku_count(self) -> int:
        return sum(len(product.skus) for product in self.products)


class StageResult(BaseModel):
    """流水线阶段的结构化返回值，调用方不需要解析控制台文本。"""

    step: StepName
    status: StepStatus
    idempotency_key: str
    reused: bool = False
    data: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[Artifact] = Field(default_factory=list)
    issues: list[ValidationIssue] = Field(default_factory=list)
