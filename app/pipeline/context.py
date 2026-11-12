"""将 Web 商品快照转换为显式的商品级流水线上下文。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.contracts import ImageTextLanguage, ProductDraft
from app.io_utils import atomic_write_text, save_json
from app.generation.detail_content import detail_sources_from_fields
from app.product_sources.contracts import ProductSourceKind


def _has_nonblank_value(value: object) -> bool:
    """把仅含空白字符的规格值视为空。"""

    return value is not None and bool(str(value).strip())


def clean_main_source(draft: ProductDraft, output_dir: Path) -> Path | None:
    """Follow generated main images back to the recorded unlabelled source."""
    # Manual retries enter the draft after upload verification; response files may describe failed uploads.
    for asset in reversed(draft.assets):
        if (
            asset.valid and asset.origin == "generated" and asset.slot == "00_product_main_plain"
            and Path(asset.path).is_file()
        ):
            return Path(asset.path)
    mains = [asset for asset in draft.assets if asset.valid and asset.role.value == "main"]
    if not mains:
        return None
    selected = mains[0]
    if (
        selected.origin != "generated" and selected.slot != "00_product_main_text"
        and "00_product_main_text" not in Path(selected.path).name
    ):
        return Path(selected.path)
    for asset in draft.assets:
        if asset.valid and (
            asset.slot == "00_product_main_plain"
            or (asset.origin == "product_processing" and asset.white_background)
        ) and Path(asset.path).is_file():
            return Path(asset.path)
    audit_path = output_dir / "image_input_audit.json"
    if audit_path.is_file():
        try:
            recorded = json.loads(audit_path.read_text(encoding="utf-8")).get("main")
            source = Path(recorded) if recorded else None
            generated_paths = {Path(asset.path).resolve() for asset in draft.assets if asset.origin == "generated"}
            if source and source.is_file() and source.resolve() not in generated_paths and "00_product_main_text" not in source.name:
                return source
        except (OSError, ValueError, TypeError):
            pass
    return None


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
    action_reference_images: list[Path] = Field(default_factory=list)
    action_reference_facts: list[str] = Field(default_factory=list)
    product_facts_path: Path
    product_draft_path: Path | None = None
    import_template_path: Path
    import_mapping_path: Path
    image_prompt_path: Path
    image_modules_path: Path
    output_dir: Path
    service_options: ServiceOptions = Field(default_factory=ServiceOptions)
    config_version: str = "v1"
    product_source: ProductSourceKind = ProductSourceKind.AMAZON
    image_text_language: ImageTextLanguage = ImageTextLanguage.EN
    template_key: str = "amazon-us-v1"
    progress_callback: Callable[[dict[str, object]], None] | None = None
    cancel_check: Callable[[], bool] | None = None
    requested_image_slot: str | None = None
    force_image_generation: bool = False
    subject_retry_strategy: bool = False
    subject_review_reason: str = ""
    image_task_attempt: int = 1

    @field_validator("output_dir")
    @classmethod
    def require_product_output_directory(cls, path: Path) -> Path:
        """输出目录必须是显式目录，防止回退到全局最近一次运行目录。"""

        if not str(path).strip():
            raise ValueError("必须提供商品独立输出目录")
        return path


def context_from_product(
    draft: ProductDraft,
    output_dir: Path,
    *,
    config_version: str = "v1",
    product_source: ProductSourceKind | str | None = None,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
    template_key: str = "amazon-us-v1",
    options: ServiceOptions | None = None,
    progress_callback: Callable[[dict[str, object]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    requested_image_slot: str | None = None,
    force_image_generation: bool = False,
    subject_retry_strategy: bool = False,
    subject_review_reason: str = "",
    image_task_attempt: int = 1,
    allow_pending_preparation: bool = False,
) -> PipelineContext:
    """把数据库商品快照物化为 worker 与生成阶段使用的商品级输入文件。"""

    from app.export.templates import get_platform_template
    from app.paths import ASSET_GUIDE, IMAGE_MODULES_CONFIG, image_prompt_path

    language = ImageTextLanguage(image_text_language)
    if product_source is None:
        from app.product_sources import source_route_for_language

        source = source_route_for_language(language).source
    else:
        source = ProductSourceKind(product_source)
    platform_template = get_platform_template(template_key)

    input_dir = output_dir / "inputs"
    input_dir.mkdir(parents=True, exist_ok=True)
    form_data = draft.form_data if isinstance(draft.form_data, dict) else {}
    action_images: list[Path] = []
    action_facts: list[str] = []
    evidence = form_data.get("_processing_action_reference")
    if template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1", "amazon-us-v1"} and isinstance(evidence, dict) and evidence.get("source") == "product_processing":
        sources = evidence.get("sources") or [evidence]
        originals_valid = isinstance(sources, list) and bool(sources)
        for action_source in sources if isinstance(sources, list) else []:
            if not isinstance(action_source, dict):
                originals_valid = False
                break
            original = next((asset for asset in draft.assets if asset.valid
                             and str(asset.id) == action_source.get("original_asset_id")
                             and asset.origin == "product_processing"
                             and asset.sha256 == action_source.get("original_sha256")), None)
            if not (original and Path(original.path).is_file()
                    and hashlib.sha256(Path(original.path).read_bytes()).hexdigest() == action_source.get("original_sha256")):
                originals_valid = False
                break
        path = Path(str(evidence.get("path") or ""))
        if (originals_valid and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest() == evidence.get("sha256")):
            action_images = [path]
            action_facts = [str(value) for value in evidence.get("facts", []) if str(value).strip()]

    def source_text(*keys: str) -> str:
        return next((str(form_data.get(key)).strip() for key in keys if form_data.get(key) not in (None, "", [])), "")

    def source_lines(*keys: str) -> list[str]:
        value = next((form_data.get(key) for key in keys if form_data.get(key) not in (None, "", [])), [])
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return [line.strip() for line in str(value or "").splitlines() if line.strip()]

    title_en = str(draft.listing.english_title.value or "").strip()
    draft_title = str(draft.title.value or "").strip()
    title_zh = source_text("title_zh", "listing_title_zh")
    if not title_zh and re.search(r"[\u3400-\u9fff]", draft_title):
        title_zh = draft_title
    bullets = [str(item.value or "").strip() for item in draft.listing.bullet_points]
    bullets_zh = source_lines("bullets_zh", "listing_bullets_zh")
    description_zh = source_text("description_zh", "listing_description_zh")
    search_terms_zh = source_text("search_terms_zh", "listing_search_terms_zh")
    seed_text = "\n".join([
        "【建议标题｜中文】", title_zh,
        "【Suggested Title | English】", title_en,
        "【五点描述｜中文】", *[f"{index}. {value}" for index, value in enumerate(bullets_zh, 1) if value],
        "【Bullet Points | English】", *[f"{index}. {value}" for index, value in enumerate(bullets, 1) if value],
        "【产品描述｜中文】", description_zh,
        "【Product Description | English】", str(draft.listing.description.value or ""),
        "【搜索词建议｜中文】", search_terms_zh,
        "【Search Terms | English】", str(draft.listing.search_terms.value or ""),
        "【属性建议】", "",
    ])
    color_count = {1: "一种", 2: "两种", 3: "三种", 4: "四种"}.get(
        len(draft.component_colors), f"{len(draft.component_colors)} 种",
    )
    color_copy = (
        f"商品采用 {'、'.join(draft.component_colors)} {color_count}颜色组合。"
        if draft.component_colors else ""
    )
    generation_contract = "\n".join(filter(None, (
        "尺寸：表单中的尺寸描述商品本体，不代表包装、外箱或运输尺寸。未提供包装尺寸时，不得推算或生成包装尺寸。",
        (
            "颜色与 SKU：当前商品仅有一个 SKU。已提供的颜色是同一商品的组成色，属于固定配色。"
            "不得将组成色转换为颜色选项、可选配色或独立变体，不得生成选择颜色、选择配色等购买指引。"
            if len(draft.skus) == 1 and draft.component_colors else ""
        ),
    )))
    generation_product_copy = "\n".join(filter(None, (seed_text, color_copy)))
    dimension_details = source_text("dimension_details")
    from app.product_preparation import preparation_current

    detail_facts = detail_sources_from_fields(form_data)
    seed_path = input_dir / "seed_listing.txt"
    facts_path = input_dir / "product_facts.json"
    draft_path = input_dir / "product_draft.json"
    previous_facts = json.loads(facts_path.read_text(encoding="utf-8")) if facts_path.exists() else {}
    same_generation_input = (
        previous_facts.get("generation_input_version") == draft.version
        and previous_facts.get("image_text_language") == language.value
        and previous_facts.get("product_source") == source.value
        and previous_facts.get("template_key") == template_key
        and (previous_facts.get("preparation") or {}).get("signature")
            == (form_data.get("_preparation") or {}).get("signature")
        and (previous_facts.get("preparation") or {}).get("current")
            == (preparation_current(draft, template_key) if "_preparation" in form_data else None)
    )
    amazon_listing_details = template_key == "amazon-us-v1" and not any(
        field in form_data for field in ("attributes", "design_inspiration", "feature_details", "function")
    )
    if amazon_listing_details:
        if same_generation_input and previous_facts.get("detail_facts_source") == "amazon-listing-v1":
            detail_facts = previous_facts["detail_facts"]
        else:
            english_details = "\n".join(filter(None, (*bullets, str(draft.listing.description.value or ""))))
            chinese_details = "\n".join(filter(None, (*bullets_zh, description_zh)))
            listing_details = (english_details or chinese_details) if language == ImageTextLanguage.EN else (chinese_details or english_details)
            detail_facts = dict.fromkeys(detail_facts, listing_details)
    prepared = form_data.get("_preparation")
    if isinstance(prepared, dict) and preparation_current(draft, template_key):
        detail_facts = prepared.get("source_details") or detail_facts
    # 同一确认版本固定生图事实，避免后续文案阶段的 LLM 回写污染本次输入。
    reuse_generation_input = (
        same_generation_input
        and previous_facts.get("component_colors") == draft.component_colors
        and previous_facts.get("sku_count") == len(draft.skus)
        and previous_facts.get("dimension_details", "") == dimension_details
        and previous_facts.get("detail_facts") == detail_facts
        and isinstance(previous_facts.get("generation_product_copy"), str)
        and isinstance(previous_facts.get("specification_copy"), str)
    )
    if reuse_generation_input:
        generation_product_copy = previous_facts["generation_product_copy"]
        specification_copy = previous_facts["specification_copy"]
    else:
        generation_product_copy = "\n".join(filter(None, (seed_text, color_copy)))
        # 表单字段单位为毫米且含义为商品本体尺寸；空值省略，不读取导入原文补回旧值。
        specification_copy = "\n".join(
            f"{label}：{format(Decimal(str(value)).normalize(), 'f')} mm"
            for label, value in (
                ("商品长度", draft.product_length.value),
                ("商品宽度", draft.product_width.value),
                ("商品高度", draft.product_height.value),
            )
            if value not in (None, "")
        )
        if dimension_details:
            specification_copy = "\n".join(filter(None, (
                specification_copy,
                "整体尺寸以当前表单长宽高为准；原文明细中的整体尺寸如有不同，不重复标注，也不据此重算部件尺寸。"
                if specification_copy else "",
                f"尺寸明细原文：\n{dimension_details}",
            )))
    detail_product_copy = "\n".join(filter(None, (title_zh, title_en or draft_title, color_copy)))
    if reuse_generation_input:
        detail_product_copy = previous_facts.get("detail_product_copy", detail_product_copy)
    # 用户保存新版本或切换语言时刷新整条流水线输入，同版本保留确认时的 seed。
    if not seed_path.exists() or not reuse_generation_input:
        atomic_write_text(seed_path, generation_product_copy)
    facts = {
        **({"preparation": {**form_data["_preparation"],
             "current": preparation_current(draft, template_key)}}
           if isinstance(form_data.get("_preparation"), dict) else {}),
        "spu": draft.spu.value, "category_id": draft.category_id.value,
        "title": draft_title or title_en,
        "title_zh": title_zh,
        "product_name": source_text("product_name") or draft_title or title_zh or title_en,
        "product_info": source_text("product_info", "description_zh", "description") or str(draft.listing.description.value or ""),
        "generation_input_version": draft.version,
        "product_source": source.value,
        "image_text_language": language.value,
        "template_key": template_key,
        "generation_product_copy": generation_product_copy,
        "generation_contract": generation_contract,
        "specification_copy": specification_copy,
        "dimension_details": dimension_details,
        "detail_facts": detail_facts,
        **({"processing_detail_evidence": {
            "extraction": form_data["_processing_extraction"],
            "sources": form_data["_processing_detail_sources"],
            "image_sha256": form_data["_processing_detail_image_sha256"],
        }} if all(form_data.get(key) for key in (
            "_processing_extraction", "_processing_detail_sources", "_processing_detail_image_sha256",
        )) else {}),
        **({"detail_product_copy": detail_product_copy} if template_key == "amazon-us-v1" else {}),
        **({"detail_facts_source": "amazon-listing-v1"} if amazon_listing_details else {}),
        "action_reference": {"policy": "processing-action-03-v1", "sha256": evidence.get("sha256"), "facts": action_facts} if action_images else None,
        "component_colors": draft.component_colors,
        **({
            "main_image_template": {
                "main_image_title": draft.main_image_title.value,
                "main_image_subtitle": draft.main_image_subtitle.value,
                "material": draft.material.value,
                "component_colors": draft.component_colors,
                "dimensions_mm": [draft.product_length.value, draft.product_width.value, draft.product_height.value],
            },
        } if template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1"} else {}),
        "prepared_white_main_sha256": next((
            asset.sha256 for asset in draft.assets
            if asset.valid and asset.role.value == "main" and asset.origin == "product_processing"
            and asset.white_background
        ), None),
        "sku_count": len(draft.skus),
        "weight_kg": draft.weight.value,
        "product_dimensions_cm": "x".join(
            "" if value in (None, "") else format((Decimal(str(value)) / Decimal("10")).normalize(), "f")
            for value in (
                draft.product_length.value, draft.product_width.value, draft.product_height.value,
            )
        ),
        "brand_id": draft.brand_id.value, "size_template_id": draft.size_template_id.value,
        "dangerous_goods_code": (
            1 if draft.dangerous_goods_code.value in (None, "") else draft.dangerous_goods_code.value
        ),
        "skus": [
            {
                "id": str(item.id), "sku": item.sku.value,
                "sku_spec_name": item.sku_spec_name.value,
                "spec_1": item.spec_1.value, "spec_2": item.spec_2.value,
                "spec_3": item.spec_3.value, "price": item.price.value, "inventory": item.stock.value,
                "upload_sku_image": item.upload_sku_image,
            }
            for item in draft.skus
        ],
    }
    if template_key == "miaoshou-crossborder-v1":
        from app.export.crossborder import publication_description, publication_issues

        issues = publication_issues(draft)
        if issues and not allow_pending_preparation:
            raise ValueError("跨境英文文案未通过检查：" + "；".join(issue.message for issue in issues))
        description = publication_description(draft)
        english_copy = "\n".join(filter(None, (
            draft_title, description,
            *[str(bullet.value or "") for bullet in draft.listing.bullet_points],
        )))
        facts.update(
            title_zh="", title=draft_title, product_name=draft_title,
            product_info=description,
            detail_facts=detail_facts if isinstance(prepared, dict) else detail_sources_from_fields({**form_data, "attributes": description}),
            generation_product_copy=english_copy,
            specification_copy="\n".join(
                f"{label}: {value} mm" for label, value in (
                    ("Length", draft.product_length.value), ("Width", draft.product_width.value),
                    ("Height", draft.product_height.value),
                ) if value is not None
            ) + ("\n" + dimension_details if dimension_details else ""),
        )
        facts["main_image_template"]["language"] = "en"
        facts["generation_contract"] += (
            "\nAll visible copy must be English. Use only the approved factual English copy. "
            "No superlatives, promotional, medical, safety, certification or environmental claims. "
            "No third-party brands, logos or character names."
        )
        atomic_write_text(seed_path, english_copy)
    # 导出业务事实每次刷新，生图输入按确认版本保留独立快照。
    save_json(facts_path, facts)
    atomic_write_text(draft_path, draft.model_dump_json(indent=2))
    main_source = clean_main_source(draft, output_dir)
    seed_images = [main_source] if main_source else []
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

        if not asset.valid or asset.origin == "generated" or asset.role.value == "style_reference":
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
        action_reference_images=action_images, action_reference_facts=action_facts,
        product_facts_path=facts_path, product_draft_path=draft_path,
        import_template_path=platform_template.template_path,
        import_mapping_path=platform_template.mapping_path, image_prompt_path=image_prompt_path(language, source),
        image_modules_path=IMAGE_MODULES_CONFIG, output_dir=output_dir,
        service_options=options or ServiceOptions(), config_version=config_version,
        product_source=source, image_text_language=language, template_key=template_key,
        progress_callback=progress_callback, cancel_check=cancel_check,
        requested_image_slot=requested_image_slot,
        force_image_generation=force_image_generation,
        subject_retry_strategy=subject_retry_strategy,
        subject_review_reason=subject_review_reason,
        image_task_attempt=max(1, image_task_attempt),
    )
