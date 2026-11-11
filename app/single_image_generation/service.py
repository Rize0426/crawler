"""单图网页任务的可恢复阶段编排。"""

from __future__ import annotations

import hashlib
import json
import mimetypes
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from dramatiq.middleware.time_limit import TimeLimitExceeded
from sqlalchemy import select, text

from app.product_sources import TaobaoCollectionError

from app.assets.oss import OssAssetStore
from app.config import configured_es_url, load_dotenv, oss_is_configured
from app.db.models import ManagedFileRecord, SingleImageJobRecord
from app.db.session import SessionLocal
from app.generation.images import (
    PRODUCT_MAIN_PLAIN_SLOT,
    PRODUCT_MAIN_SLOTS,
    PRODUCT_MAIN_TEXT_SLOT,
    compose_product_copy,
    detail_image_generation_options,
    generate_detail_image,
    generate_local_product_main_image,
    image_prompt,
    load_image_modules,
    plain_product_main_image_prompt,
    product_main_image_prompt,
)
from app.importers.vision import describe_single_product_image, select_generation_references
from app.io_utils import save_json
from app.paths import IMAGE_MODULES_CONFIG, ROOT, image_prompt_path
from app.product_sources import ProductSourceKind, source_route_for_language, source_route_for_source
from app.product_utils import normalize_product
from app.settings import get_settings
from app.single_image_generation.workflow import (
    REFERENCE_COUNT,
    _select_diverse_reference_indices,
    collect_top_product,
    download_reference_candidates,
    single_main_template_fields,
)
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited
from app.vision.reference_service import optional_generation_references, reference_supplement_reviewer


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _set_stage(db, job: SingleImageJobRecord, status: str, **snapshot: Any) -> None:
    """在外部调用前提交阶段状态，使刷新和进程重启都可观察。"""

    _check_cancelled(db, job, for_update=True)
    job.status = status
    job.stage_snapshot = {
        **(job.stage_snapshot or {}), **snapshot, "stage": status,
        "updated_at": _utc_now().isoformat(),
    }
    job.error_code = None
    job.error_message = None
    db.commit()


def _check_cancelled(db, job: SingleImageJobRecord, *, for_update: bool = False) -> None:
    """刷新任务状态；副作用回写前在 PostgreSQL 中锁行以关闭取消竞态窗口。"""

    if for_update and db.bind and db.bind.dialect.name == "postgresql":
        current = db.scalar(
            select(SingleImageJobRecord)
            .where(SingleImageJobRecord.id == job.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is None:
            raise InterruptedError("任务已删除")
    else:
        db.refresh(job)
    if job.status == "cancelled":
        raise InterruptedError("任务已取消")


def _cancelled_after_error(db, job: SingleImageJobRecord) -> bool:
    """异常分支中保留已经提交的取消状态，并释放本次行锁事务。"""

    try:
        _check_cancelled(db, job, for_update=True)
    except InterruptedError:
        db.rollback()
        return True
    return False


def _resolved_product_copy(
    description: dict[str, Any],
    job: SingleImageJobRecord,
    route,
) -> tuple[str, str, str, str]:
    """合并用户字段与视觉补全文案，并兼容没有新字段的历史快照。"""

    title = str(
        description.get("image_title")
        or getattr(job, "input_product_title", None)
        or description.get(route.title_field)
        or ""
    ).strip()
    name = str(
        description.get("product_name")
        or getattr(job, "input_product_name", None)
        or title
        or ""
    ).strip()
    info = str(
        description.get("product_info")
        or getattr(job, "input_product_info", None)
        or description.get(route.product_description_field)
        or ""
    ).strip()
    language = str(getattr(job, "image_text_language", "en"))
    return title, name, info, compose_product_copy(title, name, info, language)


def _record_job_failure(
    db,
    job: SingleImageJobRecord,
    *,
    error_code: str,
    error_message: str,
    output_dir: Path | None = None,
) -> None:
    """持久化异常中断，并为正在生成的槽位补齐可重试失败结果。"""

    db.rollback()
    if _cancelled_after_error(db, job):
        return
    snapshot = dict(job.stage_snapshot or {})
    slot = str(snapshot.get("current_image_slot") or "").strip()
    images = {
        str(item.get("slot")): dict(item)
        for item in (job.result or {}).get("images", [])
        if isinstance(item, dict) and item.get("slot")
    }
    if slot and not images.get(slot, {}).get("ok"):
        failure = {"ok": False, "slot": slot, "error": error_message[:1000]}
        images[slot] = failure
        if output_dir is not None:
            save_json(output_dir / f"{slot}.response.json", failure)
    image_results = list(images.values())
    job.status = "failed"
    job.error_code = error_code[:100]
    job.error_message = error_message[:1000]
    job.retry_slot = None
    job.next_retry_at = None
    job.result = {
        **(job.result or {}),
        "images": image_results,
        "images_ok": sum(bool(item.get("ok")) for item in image_results),
    }
    job.stage_snapshot = {
        **snapshot,
        "stage": "failed",
        "failed_image_slot": slot or None,
        "failed_at": _utc_now().isoformat(),
    }
    db.commit()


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
        if not job or job.status != "queued":
            return
        advisory_lock_key = None
        lock_connection = None
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = int.from_bytes(job.id.bytes[:8], byteorder="big", signed=True)
            # 任务会多次 commit；锁必须由固定 Connection 持有，不能依赖 ORM Session 当前连接。
            lock_connection = db.bind.connect()
            if not lock_connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}):
                lock_connection.close()
                return
            lock_connection.commit()
            advisory_lock_key = lock_key
        output_dir: Path | None = None
        try:
            output_dir = Path(job.input_path).resolve().parent.parent
            input_path = Path(job.input_path).resolve()
            config = load_dotenv(ROOT / ".env")
            product_source = ProductSourceKind(
                getattr(job, "product_source", None)
                or source_route_for_language(job.image_text_language).source.value
            )
            route = source_route_for_source(product_source)
            retry_slot = job.retry_slot
            snapshot = dict(job.stage_snapshot or {})
            description = snapshot.get("description")
            selected_paths = [Path(value) for value in snapshot.get("selected_reference_paths", [])]
            source = str(snapshot.get("source") or "")
            top1 = snapshot.get("top1") or {}
            from app.config import external_references_enabled

            if not external_references_enabled(config):
                selected_paths = []
                source = "input_main_only"
                snapshot["reference_mode"] = "input_main_only"
                job.stage_snapshot = {**snapshot, "selected_reference_paths": [],
                    "reference_fallback_reason": "external_references_disabled", "reference_file_ids": []}

            if not description:
                _set_stage(db, job, "recognizing", progress=10)
                description = describe_single_product_image(
                    input_path,
                    config,
                    job.image_text_language,
                    product_source=product_source,
                    product_title=getattr(job, "input_product_title", None) or "",
                    product_name=getattr(job, "input_product_name", None) or "",
                    product_info=getattr(job, "input_product_info", None) or "",
                )
                _check_cancelled(db, job, for_update=True)
                job.stage_snapshot = {**(job.stage_snapshot or {}), "description": description}
                db.commit()

            if not selected_paths and snapshot.get("reference_mode") != "input_main_only":
                saved_pool = snapshot.get("reference_candidate_pool")
                saved_top = snapshot.get("reference_candidate_top")
                raw_top = {}
                selected_paths = []
                selection = {}
                with optional_generation_references(
                    output_dir, [input_path], cancel_check=lambda: _check_cancelled(db, job),
                ):
                    if isinstance(saved_pool, list) and isinstance(saved_top, dict) and saved_top:
                        raw_top = dict(saved_top)
                        raw_top["_reference_candidate_pool"] = saved_pool
                    else:
                        _set_stage(db, job, "collecting", progress=30, description=description)
                        raw_top, source, _ = collect_top_product(
                            description, input_path, output_dir,
                            es_url=configured_es_url(config), config=config, headed=False,
                            image_text_language=route.language,
                            product_source=product_source,
                        )
                        job.stage_snapshot = {
                            **(job.stage_snapshot or {}), "description": description, "source": source,
                            "reference_candidate_pool": raw_top.get("_reference_candidate_pool", []),
                            "reference_candidate_top": {
                                key: value for key, value in raw_top.items() if key != "_reference_candidate_pool"
                            },
                        }
                        db.commit()
                    _check_cancelled(db, job)
                    _set_stage(db, job, "selecting_references", progress=50, description=description, source=source)
                    candidates = download_reference_candidates(
                        raw_top, output_dir / "reference_candidates", source=route.source, input_images=[input_path],
                        supplement_reviewer=reference_supplement_reviewer(
                            raw_top, [input_path], config, output_dir / "reference_gallery_review",
                        ),
                    )
                    _check_cancelled(db, job, for_update=True)
                    try:
                        selection = select_generation_references(candidates, config, count=REFERENCE_COUNT)
                        selection.setdefault("selection_mode", "local_role_classification")
                    except Exception as error:
                        selection = {
                            "selected_indices": _select_diverse_reference_indices(candidates, REFERENCE_COUNT),
                            "selection_mode": "local_visual_diversity_fallback",
                            "warnings": [f"视觉筛选不可用，已本地降级：{str(error)[:300]}"],
                        }
                    _check_cancelled(db, job, for_update=True)
                    selected_paths = [candidates[index - 1] for index in selection["selected_indices"]]
                    if not selected_paths:
                        raise ExternalReferenceUnavailable("没有选择到有效外部商品参考图")
                if not selected_paths:
                    selection = json.loads((output_dir / "reference_selection.json").read_text(encoding="utf-8"))
                    source = "input_main_only"
                fallback_reason = selection.get("fallback_reason") or raw_top.get("_reference_fallback_reason")
                source_by_file = {
                    item.get("file"): item for item in raw_top.get("_reference_selected_images", [])
                    if isinstance(item, dict) and item.get("file")
                }
                selected_sources = [
                    source_by_file[str(path.resolve())]
                    for path in selected_paths if str(path.resolve()) in source_by_file
                ]
                selection["selected_files"] = [str(path.resolve()) for path in selected_paths]
                selection["selected_sources"] = selected_sources
                save_json(output_dir / "reference_selection.json", selection)
                save_json(output_dir / "top1.json", {
                    **asdict(normalize_product(raw_top)), "source": source,
                    "reference_fallback_reason": fallback_reason,
                    "reference_selected_images": selected_sources,
                    "reference_composite_score": raw_top.get("_reference_composite_score"),
                    "reference_visual_score": raw_top.get("_reference_visual_score"),
                    "valid_reference_image_count": len(selected_sources),
                })
                reference_ids = []
                for index, path in enumerate(selected_paths, 1):
                    reference_ids.append(str(_register_file(db, job, path, kind="reference", slot=str(index)).id))
                top1 = {
                    "asin": str(raw_top.get("id") or raw_top.get("asin") or ""),
                    "title": str(raw_top.get("title") or raw_top.get("name") or ""),
                    "source": source,
                    "reference_mode": "input_main_only" if not selected_paths else "input_main_plus_references",
                    "reference_fallback_reason": fallback_reason,
                    "reference_selected_images": selected_sources,
                    "reference_composite_score": raw_top.get("_reference_composite_score"),
                    "reference_visual_score": raw_top.get("_reference_visual_score"),
                    "valid_reference_image_count": len(selected_sources),
                }
                job.stage_snapshot = {
                    **(job.stage_snapshot or {}), "description": description, "source": source,
                    "top1": top1, "selection": selection, "reference_file_ids": reference_ids,
                    "selected_reference_paths": [str(path.resolve()) for path in selected_paths],
                    "reference_mode": "input_main_only" if not selected_paths else "input_main_plus_references",
                    "reference_fallback_reason": selection.get("fallback_reason"),
                }
                db.commit()

            _check_cancelled(db, job, for_update=True)
            _set_stage(db, job, "generating", progress=65)
            template = image_prompt_path(job.image_text_language, product_source).read_text(encoding="utf-8-sig")
            modules = [
                {"slot": PRODUCT_MAIN_PLAIN_SLOT},
                {"slot": PRODUCT_MAIN_TEXT_SLOT},
                *load_image_modules(IMAGE_MODULES_CONFIG),
            ]
            if retry_slot:
                retry_index = next(
                    (index for index, module in enumerate(modules) if module["slot"] == retry_slot),
                    None,
                )
                if retry_index is None:
                    raise ValueError("待重试的图片槽位不存在")
                # 从失败槽继续后续未完成项；已有成功结果会在循环中保留并跳过。
                modules = modules[retry_index:]
            previous = {item.get("slot"): item for item in (job.result or {}).get("images", [])}
            image_attempts = dict(snapshot.get("image_attempt_counts") or {})
            references = [input_path, *selected_paths]
            prompt_dir = output_dir / "prompts"
            prompt_dir.mkdir(parents=True, exist_ok=True)
            product_title, product_name, product_info, product_copy = _resolved_product_copy(description, job, route)
            from app.generation.detail_content import detail_sources_from_fields, prepare_detail_content_plan

            detail_sources = detail_sources_from_fields({"attributes": getattr(job, "input_product_info", None) or ""})
            if isinstance(description.get("_preparation"), dict):
                detail_sources = description["_detail_sources"]
            detail_options = detail_image_generation_options(product_source, job.image_text_language)
            for module in modules:
                _check_cancelled(db, job)
                slot = module["slot"]
                if retry_slot and slot != retry_slot and previous.get(slot, {}).get("ok"):
                    continue
                is_product_main = slot in PRODUCT_MAIN_SLOTS
                slot_copy_options = {}
                if slot in detail_sources:
                    slot_copy_options = {
                        "detail_fact_copy": detail_sources[slot],
                        "detail_content_plan": prepare_detail_content_plan(
                            sources=detail_sources, input_images=[input_path],
                            language=job.image_text_language, config=config, destination=output_dir,
                            cancel_check=lambda: _check_cancelled(db, job),
                            prepared_bundle=description.get("_preparation"),
                        ),
                    }
                prompt = (
                    (
                        plain_product_main_image_prompt(
                            product_title, product_copy,
                        )
                        if slot == PRODUCT_MAIN_PLAIN_SLOT
                        else product_main_image_prompt(
                            product_title,
                            product_name,
                            product_info,
                            job.image_text_language,
                        )
                    )
                    if is_product_main
                    else image_prompt(
                        module, product_copy, template, job.image_text_language,
                        external_reference_count=len(selected_paths),
                        **slot_copy_options,
                    )
                )
                (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
                # 外部请求前提交当前槽位；异步时限中断后也能返回明确失败结果。
                job.stage_snapshot = {
                    **(job.stage_snapshot or {}),
                    "current_image_slot": slot,
                    "current_image_started_at": _utc_now().isoformat(),
                }
                db.commit()
                response = (
                    generate_local_product_main_image(
                        output_dir / "images" / f"{slot}.jpg", input_path,
                        slot=slot, product_title=product_title, product_name=product_name,
                        **({"template_fields": single_main_template_fields(product_title, product_name, job.image_text_language)}
                           if slot == PRODUCT_MAIN_TEXT_SLOT else {}),
                        cancel_check=lambda: _check_cancelled(db, job),
                    )
                    if is_product_main
                    else generate_detail_image(
                        config,
                        prompt,
                        output_dir / "images" / f"{slot}.jpg",
                        references,
                        external_reference_paths=selected_paths,
                        **detail_options,
                    )
                )
                _check_cancelled(db, job, for_update=True)
                response["slot"] = slot
                used_attempts = max(1, int(response.get("attempts") or 1))
                if response.get("ok") and response.get("output"):
                    file_record = _register_file(db, job, Path(response["output"]), kind="generated", slot=slot)
                    response = {
                        "ok": True, "slot": slot, "file_id": str(file_record.id),
                        "url": f"/api/v1/files/{file_record.id}",
                        **{key: response[key] for key in ("generation_method", "template") if key in response},
                    }
                else:
                    response = {
                        "ok": False, "slot": slot,
                        "error": str(response.get("error") or "图片生成失败")[:1000],
                    }
                previous[slot] = response
                save_json(output_dir / f"{slot}.response.json", response)
                image_attempts[slot] = int(image_attempts.get(slot) or 0) + used_attempts
                image_results = list(previous.values())
                job.result = {
                    **(job.result or {}), "images": image_results,
                    "images_ok": sum(bool(item.get("ok")) for item in image_results),
                    "top1": top1, "source": source, "product_source": product_source.value,
                }
                completed_snapshot = {
                    **(job.stage_snapshot or {}),
                    "image_attempt_counts": image_attempts,
                    "last_image_slot": slot,
                    "last_image_finished_at": _utc_now().isoformat(),
                }
                completed_snapshot.pop("current_image_slot", None)
                completed_snapshot.pop("current_image_started_at", None)
                job.stage_snapshot = completed_snapshot
                db.commit()
                if not response.get("ok"):
                    job.status = "failed"
                    job.retry_slot = None
                    job.next_retry_at = None
                    job.error_code = "IMAGE_RETRY_EXHAUSTED"
                    job.error_message = f"图片槽位 {slot} 网络重试耗尽后仍失败，任务中止：{response.get('error', '')}"[:1000]
                    db.commit()
                    return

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
                    _check_cancelled(db, job, for_update=True)
                    file_record.public_url = uploaded.get("public_url")
                    file_record.public_verified = bool(uploaded.get("public_reachable"))
                    # 每个对象单独提交，避免等待后续网络调用期间长期持有任务行锁。
                    db.commit()

            _check_cancelled(db, job, for_update=True)
            images = list(previous.values())
            success_count = sum(bool(item.get("ok")) for item in images)
            expected_count = len(load_image_modules(IMAGE_MODULES_CONFIG)) + len(PRODUCT_MAIN_SLOTS)
            job.status = "completed" if success_count == expected_count else "partial"
            job.retry_slot = None
            job.next_retry_at = None
            job.result = {
                **(job.result or {}), "images": images, "images_ok": success_count,
                "top1": top1, "source": source, "product_source": product_source.value,
                "image_text_language": job.image_text_language,
            }
            job.stage_snapshot = {**(job.stage_snapshot or {}), "progress": 100, "stage": job.status}
            db.commit()
        except VisionRateLimited as error:
            if _cancelled_after_error(db, job):
                return
            job.retry_count += 1
            if job.retry_count >= max(1, get_settings().max_rate_limit_retries):
                job.status = "failed"
                job.next_retry_at = None
                job.error_code = "VISION_RATE_LIMIT_EXHAUSTED"
                job.error_message = "视觉服务限流重试次数已耗尽"
            else:
                job.status = "waiting_rate_limit"
                job.next_retry_at = _utc_now() + timedelta(seconds=error.retry_after)
                job.error_code = error.code
                job.error_message = str(error)
            db.commit()
        except ExternalReferenceUnavailable as error:
            if _cancelled_after_error(db, job):
                return
            retries = int((job.stage_snapshot or {}).get("external_reference_retry_count") or 0)
            if retries < 1:
                delay = min(60 * (2 ** retries), 3600)
                job.status = "waiting_rate_limit"
                job.stage_snapshot = {
                    **(job.stage_snapshot or {}),
                    "stage": "waiting_external_reference",
                    "external_reference_retry_count": retries + 1,
                    "retry_reason": str(error)[:1000],
                }
                job.retry_count += 1
                job.next_retry_at = _utc_now() + timedelta(seconds=delay)
                job.error_code = error.code
                job.error_message = str(error)[:1000]
            else:
                job.status = "failed"
                job.next_retry_at = None
                job.error_code = error.code
                job.error_message = f"单次延迟重试后仍无外部商品参考图，任务中止：{str(error)}"[:1000]
            db.commit()
        except InterruptedError:
            db.rollback()
        except TimeLimitExceeded:
            _record_job_failure(
                db,
                job,
                error_code="IMAGE_WORKER_TIME_LIMIT",
                error_message="单图任务超过 worker 执行时限，当前图片生成已停止，可重新生成该图片",
                output_dir=output_dir,
            )
        except TaobaoCollectionError as error:
            if _cancelled_after_error(db, job):
                return
            job.status = "failed"
            job.error_code = error.code
            job.error_message = str(error)[:1000]
            db.commit()
        except Exception as error:
            _record_job_failure(
                db,
                job,
                error_code=type(error).__name__,
                error_message=str(error) or "单图任务执行失败",
                output_dir=output_dir,
            )
        finally:
            if advisory_lock_key is not None and lock_connection is not None:
                try:
                    lock_connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": advisory_lock_key},
                    )
                    lock_connection.commit()
                finally:
                    lock_connection.close()
