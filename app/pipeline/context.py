"""商品级流水线上下文。

上下文把所有输入路径显式绑定到一个商品。CLI 兼容入口可以使用
``default_context``，Web worker 则必须从数据库快照构建上下文。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.contracts import ImageTextLanguage, ProductDraft


def _has_nonblank_value(value: object) -> bool:
    """把仅含空白字符的规格值视为空。"""

    return value is not None and bool(str(value).strip())


class ServiceOptions(BaseModel):
    offline: bool = False
    skip_copy: bool = False
    skip_images: bool = False
    skip_oss: bool = False
    skip_visuals: bool = False


class PipelineAssetRef(BaseModel):
    """流水线使用的图片角色快照，确保页面编排能进入上传和导出阶段。"""

    path: Path
    role: str
    sku_id: UUID | None = None
    sku_labels: list[str] = Field(default_factory=list)
    position: int = 0
    white_background: bool = False


class PipelineContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    product_id: UUID = Field(default_factory=uuid4)
    seed_listing_path: Path
    asset_guide_path: Path
    seed_images: list[Path]
    input_assets: list[PipelineAssetRef] = Field(default_factory=list)
    reference_images: list[Path] = Field(default_factory=list)
    product_facts_path: Path
    import_template_path: Path
    import_mapping_path: Path
    image_prompt_path: Path
    image_modules_path: Path
    output_dir: Path
    service_options: ServiceOptions = Field(default_factory=ServiceOptions)
    config_version: str = "v1"
    image_text_language: ImageTextLanguage = ImageTextLanguage.EN

    @field_validator("output_dir")
    @classmethod
    def require_product_output_directory(cls, path: Path) -> Path:
        """输出目录必须是显式目录，防止回退到全局最近一次运行目录。"""

        if not str(path).strip():
            raise ValueError("必须提供商品独立输出目录")
        return path


def default_context(
    output_dir: Path | None = None,
    *,
    options: ServiceOptions | None = None,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> PipelineContext:
    """为原 CLI 构建兼容上下文；业务阶段自身不读取 ``app.paths``。"""

    from app.paths import (
        ASSET_GUIDE,
        IMAGE_MODULES_CONFIG,
        IMPORT_MAPPING,
        IMPORT_TEMPLATE,
        INITIAL_SAMPLE_DIR,
        PRODUCT_FACTS,
        REFERENCE_IMAGES,
        ROOT,
        SEED_IMAGE,
        SEED_TXT,
        image_prompt_path,
    )
    language = ImageTextLanguage(image_text_language)

    seed_images = sorted(
        path for path in INITIAL_SAMPLE_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    ) or [SEED_IMAGE]
    return PipelineContext(
        seed_listing_path=SEED_TXT,
        asset_guide_path=ASSET_GUIDE,
        seed_images=seed_images,
        input_assets=[
            PipelineAssetRef(path=path, role="main" if index == 0 else "other", position=index)
            for index, path in enumerate(seed_images)
        ],
        reference_images=REFERENCE_IMAGES,
        product_facts_path=PRODUCT_FACTS,
        import_template_path=IMPORT_TEMPLATE,
        import_mapping_path=IMPORT_MAPPING,
        image_prompt_path=image_prompt_path(language),
        image_modules_path=IMAGE_MODULES_CONFIG,
        output_dir=output_dir or ROOT / "output" / "cli",
        service_options=options or ServiceOptions(),
        image_text_language=language,
    )


def context_from_product(
    draft: ProductDraft,
    output_dir: Path,
    *,
    config_version: str = "v1",
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
    options: ServiceOptions | None = None,
) -> PipelineContext:
    """把数据库商品快照转换为旧 CLI 能力所需的显式商品级输入文件。"""

    from app.paths import ASSET_GUIDE, IMAGE_MODULES_CONFIG, IMPORT_MAPPING, IMPORT_TEMPLATE, image_prompt_path

    language = ImageTextLanguage(image_text_language)

    input_dir = output_dir / "inputs"
    input_dir.mkdir(parents=True, exist_ok=True)
    title_en = str(draft.listing.english_title.value or "").strip()
    title_zh = str(draft.title.value or "").strip()
    title = title_zh if language == ImageTextLanguage.ZH_CN and title_zh else (title_en or title_zh)
    bullets = [str(item.value or "").strip() for item in draft.listing.bullet_points]
    seed_text = "\n".join([
        "【建议标题｜中文】", title_zh,
        "【Suggested Title | English】", title_en,
        "【五点描述｜中文】", "",
        "【Bullet Points | English】", *[f"{index}. {value}" for index, value in enumerate(bullets, 1) if value],
        "【产品描述｜中文】", "",
        "【Product Description | English】", str(draft.listing.description.value or ""),
        "【搜索词建议｜中文】", "",
        "【Search Terms | English】", str(draft.listing.search_terms.value or ""),
        "【属性建议】", "",
    ])
    seed_path = input_dir / "seed_listing.txt"
    facts_path = input_dir / "product_facts.json"
    previous_facts = json.loads(facts_path.read_text(encoding="utf-8")) if facts_path.exists() else {}
    # 同一确认版本固定生图事实，避免后续文案阶段的 LLM 回写污染本次输入。
    reuse_generation_input = (
        previous_facts.get("generation_input_version") == draft.version
        and previous_facts.get("image_text_language") == language.value
        and isinstance(previous_facts.get("generation_product_copy"), str)
        and isinstance(previous_facts.get("specification_copy"), str)
    )
    if reuse_generation_input:
        generation_product_copy = previous_facts["generation_product_copy"]
        specification_copy = previous_facts["specification_copy"]
    else:
        generation_product_copy = seed_text
        # 表单字段单位为毫米且含义为包装尺寸；空值省略，不读取导入原文补回旧值。
        specification_copy = "\n".join(
            f"{label}：{format(Decimal(str(value)).normalize(), 'f')} mm"
            for label, value in (
                ("包装长度", draft.package_length.value),
                ("包装宽度", draft.package_width.value),
                ("包装高度", draft.package_height.value),
            )
            if value not in (None, "")
        )
    # 用户保存新版本或切换语言时刷新整条流水线输入，同版本保留确认时的 seed。
    if not seed_path.exists() or not reuse_generation_input:
        seed_path.write_text(generation_product_copy, encoding="utf-8")
    facts = {
        "spu": draft.spu.value, "category_id": draft.category_id.value,
        "generation_input_version": draft.version,
        "image_text_language": language.value,
        "generation_product_copy": generation_product_copy,
        "specification_copy": specification_copy,
        "weight_kg": draft.weight.value,
        "package_dimensions_cm": "x".join(
            "" if value in (None, "") else format((Decimal(str(value)) / Decimal("10")).normalize(), "f")
            for value in (
                draft.package_length.value, draft.package_width.value, draft.package_height.value,
            )
        ),
        "brand_id": draft.brand_id.value, "size_template_id": draft.size_template_id.value,
        "dangerous_goods_code": (
            1 if draft.dangerous_goods_code.value in (None, "") else draft.dangerous_goods_code.value
        ),
        "skus": [
            {
                "id": str(item.id), "sku": item.sku.value,
                "spec_1": item.spec_1.value, "spec_2": item.spec_2.value,
                "spec_3": item.spec_3.value, "price": item.price.value, "inventory": item.stock.value,
                "upload_sku_image": item.upload_sku_image,
            }
            for item in draft.skus
        ],
    }
    # 导出业务事实每次刷新，生图输入按确认版本保留独立快照。
    facts_path.write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8")
    main_assets = [asset for asset in draft.assets if asset.valid and asset.role.value == "main"]
    seed_images = [Path(main_assets[0].path)] if main_assets else []
    reference_images = [
        Path(asset.path) for asset in draft.assets
        if asset.valid and asset.role.value == "style_reference"
    ]
    skus_by_id = {sku.id: sku for sku in draft.skus}
    spec_fields_by_role = {
        "spec_1_image": "spec_1",
        "spec_2_image": "spec_2",
        "spec_3_image": "spec_3",
    }

    def is_selected_for_upload(asset) -> bool:
        """可选变体图片只有完成 SKU 关联且槽位启用时才进入上传阶段。"""

        if not asset.valid or asset.role.value == "style_reference":
            return False
        if asset.role.value == "sku":
            sku = skus_by_id.get(asset.sku_id)
            return bool(sku and sku.upload_sku_image)
        spec_field = spec_fields_by_role.get(asset.role.value)
        if spec_field:
            sku = skus_by_id.get(asset.sku_id)
            return bool(sku and _has_nonblank_value(getattr(sku, spec_field).value))
        return True

    input_assets = [
        PipelineAssetRef(
            path=Path(asset.path), role=asset.role.value, sku_id=asset.sku_id,
            sku_labels=asset.sku_labels, position=asset.position,
            white_background=asset.white_background,
        )
        for asset in sorted(draft.assets, key=lambda item: item.position)
        if is_selected_for_upload(asset)
    ]
    return PipelineContext(
        product_id=draft.id, seed_listing_path=seed_path, asset_guide_path=ASSET_GUIDE,
        seed_images=seed_images, input_assets=input_assets, reference_images=reference_images,
        product_facts_path=facts_path, import_template_path=IMPORT_TEMPLATE,
        import_mapping_path=IMPORT_MAPPING, image_prompt_path=image_prompt_path(language),
        image_modules_path=IMAGE_MODULES_CONFIG, output_dir=output_dir,
        service_options=options or ServiceOptions(), config_version=config_version,
        image_text_language=language,
    )
