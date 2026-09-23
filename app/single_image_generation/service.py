"""单图网页任务的可恢复阶段编排。"""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.product_sources import TaobaoCollectionError

from app.assets.oss import OssAssetStore
from app.config import configured_es_url, load_dotenv, oss_is_configured
from app.db.models import ManagedFileRecord, SingleImageJobRecord
from app.db.session import SessionLocal
from app.generation.images import generate_detail_image, image_prompt, load_image_modules
from app.importers.vision import describe_single_product_image, select_generation_references
from app.io_utils import save_json
from app.paths import IMAGE_MODULES_CONFIG, ROOT, image_prompt_path
from app.product_sources import source_route_for_language
from app.product_utils import normalize_product
from app.single_image_generation.workflow import (
    REFERENCE_COUNT,
    _select_diverse_reference_indices,
    collect_top_product,
    download_reference_candidates,
)
from app.vision.contracts import VisionRateLimited


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _set_stage(db, job: SingleImageJobRecord, status: str, **snapshot: Any) -> None:
    """在外部调用前提交阶段状态，使刷新和进程重启都可观察。"""

    job.status = status
    job.stage_snapshot = {
        **(job.stage_snapshot or {}), **snapshot, "stage": status,
        "updated_at": _utc_now().isoformat(),
    }
    job.error_code = None
    job.error_message = None
    db.commit()


def _check_cancelled(db, job: SingleImageJobRecord) -> None:
    db.refresh(job)
    if job.status == "cancelled":
        raise InterruptedError("任务已取消")


def _register_file(
    db, job: SingleImageJobRecord, path: Path, *, kind: str, slot: str | None = None,
    public_url: str | None = None, public_verified: bool = False,
) -> ManagedFileRecord:
    """按任务、类型和槽位幂等登记受管文件。"""

    existing = db.scalar(select(ManagedFileRecord).where(
        ManagedFileRecord.single_image_job_id == job.id,
        ManagedFileRecord.kind == kind,
        ManagedFileRecord.slot == slot,
    ))
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    record = existing or ManagedFileRecord(
        owner_id=job.owner_id, single_image_job_id=job.id, kind=kind, slot=slot,
        storage_path=str(path.resolve()), filename=path.name, mime_type=mime,
        size_bytes=path.stat().st_size, sha256=digest,
    )
    record.storage_path = str(path.resolve())
    record.filename = path.name
    record.mime_type = mime
    record.size_bytes = path.stat().st_size
    record.sha256 = digest
    record.public_url = public_url
    record.public_verified = public_verified
    if existing is None:
        db.add(record)
    db.flush()
    return record


def execute_single_image_job(job_id: UUID) -> None:
    """执行完整任务或任务快照指定的单槽位重试。"""

    with SessionLocal() as db:
        job = db.get(SingleImageJobRecord, job_id)
        if not job or job.status in {"completed", "cancelled"}:
            return
        output_dir = Path(job.input_path).resolve().parent.parent
        input_path = Path(job.input_path).resolve()
        config = load_dotenv(ROOT / ".env")
        route = source_route_for_language(job.image_text_language)
        retry_slot = job.retry_slot
        try:
            snapshot = dict(job.stage_snapshot or {})
            description = snapshot.get("description")
            selected_paths = [Path(value) for value in snapshot.get("selected_reference_paths", [])]
            source = str(snapshot.get("source") or "")
            top1 = snapshot.get("top1") or {}

            if not description or not selected_paths:
                _set_stage(db, job, "recognizing", progress=10)
                description = describe_single_product_image(input_path, config, job.image_text_language)
                _check_cancelled(db, job)

                _set_stage(db, job, "collecting", progress=30, description=description)
                raw_top, source, _ = collect_top_product(
                    description, input_path, output_dir,
                    es_url=configured_es_url(config), config=config, headed=False,
                    image_text_language=job.image_text_language,
                )
                _check_cancelled(db, job)

                _set_stage(db, job, "selecting_references", progress=50, description=description, source=source)
                candidates = download_reference_candidates(
                    raw_top, output_dir / "reference_candidates", source=route.source,
                )
                # 下载验证可能切换候选，保证运行目录中的 Top1 与任务快照一致。
                save_json(output_dir / "top1.json", {
                    **asdict(normalize_product(raw_top)), "source": source,
                    "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
                })
                try:
                    selection = select_generation_references(candidates, config, count=REFERENCE_COUNT)
                    selection["selection_mode"] = "llm_role_coverage"
                except Exception as error:
                    selection = {
                        "selected_indices": _select_diverse_reference_indices(candidates, REFERENCE_COUNT),
                        "selection_mode": "local_visual_diversity_fallback",
                        "warnings": [f"视觉筛选不可用，已本地降级：{str(error)[:300]}"],
                    }
                selected_paths = [candidates[index - 1] for index in selection["selected_indices"]]
                reference_ids = []
                for index, path in enumerate(selected_paths, 1):
                    reference_ids.append(str(_register_file(db, job, path, kind="reference", slot=str(index)).id))
                top1 = {
                    "asin": str(raw_top.get("id") or raw_top.get("asin") or ""),
                    "title": str(raw_top.get("title") or raw_top.get("name") or ""),
                    "source": source,
                }
                job.stage_snapshot = {
                    **(job.stage_snapshot or {}), "description": description, "source": source,
                    "top1": top1, "selection": selection, "reference_file_ids": reference_ids,
                    "selected_reference_paths": [str(path.resolve()) for path in selected_paths],
                }
                db.commit()

            _check_cancelled(db, job)
            _set_stage(db, job, "generating", progress=65)
            template = image_prompt_path(job.image_text_language).read_text(encoding="utf-8-sig")
            modules = load_image_modules(IMAGE_MODULES_CONFIG)
            if retry_slot:
                modules = [module for module in modules if module["slot"] == retry_slot]
                if not modules:
                    raise ValueError("待重试的图片槽位不存在")
            previous = {item.get("slot"): item for item in (job.result or {}).get("images", [])}
            references = [input_path, *selected_paths]
            prompt_dir = output_dir / "prompts"
            prompt_dir.mkdir(parents=True, exist_ok=True)
            for module in modules:
                _check_cancelled(db, job)
                slot = module["slot"]
                prompt = image_prompt(
                    module["brief"], str(description[route.product_description_field]), template,
                    job.image_text_language,
                )
                (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
                response = generate_detail_image(
                    config, prompt, output_dir / "images" / f"{slot}.jpg", references,
                )
                response["slot"] = slot
                if response.get("ok") and response.get("output"):
                    file_record = _register_file(db, job, Path(response["output"]), kind="generated", slot=slot)
                    response = {
                        "ok": True, "slot": slot, "file_id": str(file_record.id),
                        "url": f"/api/v1/files/{file_record.id}",
                    }
                else:
                    response = {
                        "ok": False, "slot": slot,
                        "error": str(response.get("error") or "图片生成失败")[:1000],
                    }
                previous[slot] = response
                save_json(output_dir / f"{slot}.response.json", response)
                job.result = {
                    **(job.result or {}), "images": list(previous.values()),
                    "top1": top1, "source": source,
                }
                db.commit()

            if job.upload_to_oss:
                if not oss_is_configured(config):
                    raise RuntimeError("已选择上传 OSS，但 OSS 配置不完整")
                _set_stage(db, job, "uploading", progress=90)
                store = OssAssetStore(config)
                generated = db.scalars(select(ManagedFileRecord).where(
                    ManagedFileRecord.single_image_job_id == job.id,
                    ManagedFileRecord.kind == "generated",
                )).all()
                for file_record in generated:
                    uploaded = store.upload(
                        Path(file_record.storage_path), product_id=str(job.id),
                        role=file_record.slot or "detail",
                    )
                    file_record.public_url = uploaded.get("public_url")
                    file_record.public_verified = bool(uploaded.get("public_reachable"))
                db.commit()

            images = list(previous.values())
            success_count = sum(bool(item.get("ok")) for item in images)
            expected_count = len(load_image_modules(IMAGE_MODULES_CONFIG))
            job.status = "completed" if success_count == expected_count else "partial"
            job.retry_slot = None
            job.next_retry_at = None
            job.result = {
                **(job.result or {}), "images": images, "images_ok": success_count,
                "top1": top1, "source": source,
                "image_text_language": job.image_text_language,
            }
            job.stage_snapshot = {**(job.stage_snapshot or {}), "progress": 100, "stage": job.status}
            db.commit()
        except VisionRateLimited as error:
            job.status = "waiting_rate_limit"
            job.retry_count += 1
            job.next_retry_at = _utc_now() + timedelta(seconds=error.retry_after)
            job.error_code = error.code
            job.error_message = str(error)
            db.commit()
            raise
        except InterruptedError:
            db.rollback()
        except TaobaoCollectionError as error:
            job.status = "failed"
            job.error_code = error.code
            job.error_message = str(error)[:1000]
            db.commit()
        except Exception as error:
            job.status = "failed"
            job.error_code = type(error).__name__[:100]
            job.error_message = str(error)[:1000]
            db.commit()
