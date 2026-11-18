"""Batch creation and template metadata endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.dependencies import current_user_id
from app.api.schemas import BatchCreate, BatchSummary, PlatformTemplateResponse
from app.db.models import BatchRecord
from app.db.session import get_db
from app.domain.contracts import BatchStatus, ImageTextLanguage
from app.export.templates import TEMPLATES, get_platform_template


router = APIRouter(prefix="/api/v1")
Db = Annotated[Session, Depends(get_db)]
User = Annotated[str, Depends(current_user_id)]


@router.post("/batches", response_model=BatchSummary, status_code=201)
def create_batch(payload: BatchCreate, db: Db, user_id: User) -> BatchSummary:
    template = get_platform_template(payload.template_key)
    if template.copy_language == ImageTextLanguage.ZH_CN and payload.image_text_language != ImageTextLanguage.ZH_CN:
        raise HTTPException(status_code=422, detail="妙手模板（支持抖音抖店、小红书千帆）固定使用中文图片文案")
    if template.required_image_language and payload.image_text_language != template.required_image_language:
        raise HTTPException(status_code=422, detail="当前模板固定使用英文图片文案")
    record = BatchRecord(
        name=payload.name, owner_id=user_id, platform=template.platform,
        marketplace=template.marketplace, language=template.language,
        product_source=payload.product_source.value,
        image_text_language=payload.image_text_language.value,
        template_key=template.key,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return BatchSummary(
        id=record.id, name=record.name, status=BatchStatus.DRAFT,
        platform=record.platform, marketplace=record.marketplace,
        language=record.language, template_key=record.template_key,
        product_source=record.product_source,
        image_text_language=record.image_text_language,
    )


@router.get("/platform-templates", response_model=list[PlatformTemplateResponse])
def list_platform_templates(user_id: User) -> list[PlatformTemplateResponse]:
    """Return the server-owned template options used by batch creation."""

    return [
        PlatformTemplateResponse(
            key=item.key, label=item.label, platform=item.platform,
            marketplace=item.marketplace, language=item.language,
            rules_summary=item.rules_summary,
            form_profile=item.form_profile,
            title_label=item.title_label,
            title_min_length=item.title_min_length,
            title_max_length=item.title_max_length,
            title_language=item.title_language,
            spec_format=item.spec_format,
            spec_required=item.spec_required,
            max_spec_dimensions=item.max_spec_dimensions,
            image_profile=item.image_profile,
            export_profile=item.export_profile,
        )
        for item in TEMPLATES.values()
    ]
