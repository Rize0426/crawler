"""可独立调用且支持幂等复用的商品流水线阶段。

当前模块先提供稳定的阶段协议、输入校验和 manifest 复用。现有生成逻辑可逐步迁入
对应 handler，不改变 API/worker 调用接口。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

from app.domain.contracts import IssueLevel, StageResult, StepName, StepStatus, ValidationIssue
from app.io_utils import save_json
from app.pipeline.context import PipelineContext


def _file_fingerprint(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"path": str(path), "missing": True}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"path": str(path.resolve()), "size": path.stat().st_size, "sha256": digest}


def idempotency_key(context: PipelineContext, step: StepName) -> str:
    """使用商品输入哈希、配置版本和阶段名生成稳定幂等键。"""

    paths = [
        context.seed_listing_path,
        context.asset_guide_path,
        context.product_facts_path,
        context.import_template_path,
        context.import_mapping_path,
        *context.seed_images,
        *context.reference_images,
    ]
    payload = {
        "product_id": str(context.product_id),
        "step": step.value,
        "config_version": context.config_version,
        "image_text_language": context.image_text_language.value,
        "inputs": [_file_fingerprint(path) for path in paths],
        "input_assets": context.model_dump(mode="json", include={"input_assets"})["input_assets"],
        "service_options": context.service_options.model_dump(mode="json"),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _run_stage(
    context: PipelineContext,
    step: StepName,
    handler: Callable[[PipelineContext], tuple[dict[str, Any], list[ValidationIssue]]],
) -> StageResult:
    context.output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = context.output_dir / "manifests" / f"{step.value}.json"
    key = idempotency_key(context, step)
    if manifest_path.is_file():
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        if saved.get("idempotency_key") == key and saved.get("status") == StepStatus.SUCCEEDED:
            return StageResult.model_validate({**saved, "reused": True})

    data, issues = handler(context)
    status = StepStatus.FAILED if any(issue.level == IssueLevel.ERROR for issue in issues) else StepStatus.SUCCEEDED
    result = StageResult(step=step, status=status, idempotency_key=key, data=data, issues=issues)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    save_json(manifest_path, result.model_dump(mode="json"))
    return result


def validate_input(context: PipelineContext) -> StageResult:
    """仅校验当前商品输入，不访问外部服务。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        issues: list[ValidationIssue] = []
        required = {
            "seed_listing": current.seed_listing_path,
            "asset_guide": current.asset_guide_path,
            "product_facts": current.product_facts_path,
            "import_template": current.import_template_path,
            "import_mapping": current.import_mapping_path,
        }
        for field, path in required.items():
            if not path.is_file():
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR,
                    code="INPUT_FILE_MISSING",
                    message=f"缺少输入文件: {path}",
                    product_id=current.product_id,
                    field=field,
                ))
        for path in [*current.seed_images, *current.reference_images]:
            try:
                with Image.open(path) as image:
                    image.verify()
            except Exception as error:
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR,
                    code="INVALID_IMAGE",
                    message=f"图片无法解码: {path.name}: {error}",
                    product_id=current.product_id,
                    field="assets",
                ))
        return {"validated_file_count": len(required) + len(current.seed_images) + len(current.reference_images)}, issues

    return _run_stage(context, StepName.VALIDATE_INPUT, handler)


def collect_candidates(context: PipelineContext) -> StageResult:
    """执行 Elasticsearch 采集，并在不足时调用既有浏览器回退。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.config import configured_es_url, load_dotenv
        from app.product_sources import (
            ProductDetailRequest,
            ProductSearchRequest,
            ProductSourceKind,
            TaobaoCollectionError,
            default_adapters,
            ensure_taobao_search_succeeded,
            source_route_for_language,
        )
        from app.product_utils import normalize_product
        from app.seed import extract_seed_content
        from run_pipeline import (
            DETAIL_CANDIDATES, build_search_queries, dedupe_products,
            extract_core_phrase, fetch_es_candidates, is_digital_product,
            needs_browser_fallback, rank_products, run_browser_collection, strict_relevance,
        )

        issues: list[ValidationIssue] = []
        route = source_route_for_language(current.image_text_language)
        seed = extract_seed_content(
            current.seed_listing_path.read_text(encoding="utf-8-sig"), current.image_text_language,
        )
        core_phrase = extract_core_phrase(seed["title"], current.image_text_language)
        queries = build_search_queries(core_phrase, seed["title"], current.image_text_language)
        seed_is_digital = is_digital_product(" ".join(seed.values()))
        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        es_raw: list[dict[str, Any]] = []
        if route.source == ProductSourceKind.AMAZON and not current.service_options.offline:
            try:
                es_raw = fetch_es_candidates(configured_es_url(config), core_phrase)
            except Exception as error:
                issues.append(ValidationIssue(
                    level=IssueLevel.WARNING, code="ES_COLLECTION_FAILED",
                    message=f"内网候选采集失败：{str(error)[:500]}", product_id=current.product_id,
                ))
        es_relevant = [
            item for item in es_raw
            if strict_relevance(item, core_phrase, seed_is_digital=seed_is_digital, language=current.image_text_language)
        ]
        browser_relevant: list[dict[str, Any]] = []
        browser_audits: list[dict[str, Any]] = []
        taobao_collection_failed = False
        if (
            route.source == ProductSourceKind.AMAZON
            and needs_browser_fallback(len(dedupe_products(es_relevant)))
            and not current.service_options.offline
        ):
            try:
                browser_raw, search_audit = run_browser_collection(
                    current.output_dir, queries, details=0, pages=2, headed=False,
                )
                browser_audits.append(search_audit)
                browser_relevant = [
                    item for item in browser_raw
                    if strict_relevance(item, core_phrase, seed_is_digital=seed_is_digital, language=current.image_text_language)
                ]
                preliminary_raw = dedupe_products([*es_relevant, *browser_relevant])
                preliminary_ranked = rank_products(
                    [normalize_product(item) for item in preliminary_raw], seed["title"],
                    core_phrase, current.seed_images, use_visuals=False,
                    language=current.image_text_language,
                )
                raw_by_asin = {str(item.get("id") or ""): item for item in preliminary_raw}
                detail_raw = [
                    raw_by_asin[item.asin] for item in preliminary_ranked[:DETAIL_CANDIDATES]
                    if item.asin in raw_by_asin
                ]
                detail_input = current.output_dir / "detail_candidates.json"
                save_json(detail_input, detail_raw)
                enriched, detail_audit = run_browser_collection(
                    current.output_dir, queries, products_in=detail_input,
                    details=len(detail_raw), pages=1, headed=False,
                )
                browser_audits.append(detail_audit)
                browser_relevant = enriched
            except Exception as error:
                issues.append(ValidationIssue(
                    level=IssueLevel.WARNING, code="BROWSER_COLLECTION_FAILED",
                    message=f"浏览器候选采集失败：{str(error)[:500]}", product_id=current.product_id,
                ))
        # 中文路由不访问 Amazon ES，直接使用淘宝 Playwright 搜索/详情适配器。
        if route.source == ProductSourceKind.TAOBAO and not current.service_options.offline:
            adapter = default_adapters()[route.source]
            search_result = adapter.collect_candidates(ProductSearchRequest(
                queries=tuple(queries), output_dir=current.output_dir, pages=2, headed=False,
            ))
            browser_audits.append(search_result.audit)
            try:
                ensure_taobao_search_succeeded(search_result.audit)
            except TaobaoCollectionError as error:
                taobao_collection_failed = True
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code=error.code,
                    message=str(error)[:500], product_id=current.product_id,
                ))
            if not taobao_collection_failed:
                taobao_raw = dedupe_products(search_result.records)
                browser_relevant = [
                    item for item in taobao_raw
                    if strict_relevance(
                        item, core_phrase, seed_is_digital=seed_is_digital,
                        language=current.image_text_language,
                    )
                ]
                preliminary_ranked = rank_products(
                    [normalize_product(item) for item in browser_relevant], seed["title"], core_phrase,
                    current.seed_images, use_visuals=False, language=current.image_text_language,
                )
                raw_by_id = {
                    str(item.get("id") or item.get("asin") or ""): item
                    for item in browser_relevant
                }
                detail_raw = [
                    raw_by_id[item.asin] for item in preliminary_ranked[:DETAIL_CANDIDATES]
                    if item.asin in raw_by_id
                ]
                if detail_raw:
                    detail_result = adapter.enrich_details(ProductDetailRequest(
                        records=tuple(detail_raw), output_dir=current.output_dir,
                        limit=len(detail_raw), headed=False,
                    ))
                    browser_audits.append(detail_result.audit)
                    browser_relevant = detail_result.records

        combined = [
            item for item in dedupe_products([*es_relevant, *browser_relevant])
            if strict_relevance(
                item, core_phrase, seed_is_digital=seed_is_digital,
                language=current.image_text_language,
            )
        ]
        if not combined and not taobao_collection_failed:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="NO_RELEVANT_CANDIDATES",
                message="未采集到严格相关商品，无法继续排序", product_id=current.product_id,
            ))
        save_json(current.output_dir / "es_candidates.json", es_raw)
        save_json(current.output_dir / "es_relevant.json", es_relevant)
        save_json(current.output_dir / "browser_audits.json", browser_audits)
        save_json(current.output_dir / "relevant_candidates.json", combined)
        return {
            "source": route.source.value, "core_phrase": core_phrase, "queries": queries,
            "es_count": len(es_relevant), "browser_count": len(browser_relevant),
            "combined_count": len(combined),
        }, issues

    return _run_stage(context, StepName.COLLECT_CANDIDATES, handler)


def rank_candidates(context: PipelineContext) -> StageResult:
    """按公开信号、文本和本地图片相似度生成可审计 Top 10。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from dataclasses import asdict
        from app.export.excel import write_top_csv
        from app.product_utils import normalize_product
        from app.seed import extract_seed_content
        from run_pipeline import MIN_TOP_COUNT, extract_core_phrase, rank_products

        source = current.output_dir / "relevant_candidates.json"
        raw = json.loads(source.read_text(encoding="utf-8"))
        seed = extract_seed_content(
            current.seed_listing_path.read_text(encoding="utf-8-sig"), current.image_text_language,
        )
        core_phrase = extract_core_phrase(seed["title"], current.image_text_language)
        ranked = rank_products(
            [normalize_product(item) for item in raw], seed["title"], core_phrase,
            current.seed_images,
            use_visuals=not current.service_options.skip_visuals and not current.service_options.offline,
            language=current.image_text_language,
        )
        top = ranked[:MIN_TOP_COUNT]
        write_top_csv(top, current.output_dir / "top10_current_public_signals.csv")
        save_json(current.output_dir / "top10.json", [asdict(item) for item in top])
        issues = []
        if len(top) < MIN_TOP_COUNT:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="TOP10_INCOMPLETE",
                message=f"严格相关候选只有 {len(top)} 个，未达到 10 个", product_id=current.product_id,
            ))
        return {"top_count": len(top), "ranking_file": str((current.output_dir / "top10.json").resolve())}, issues

    return _run_stage(context, StepName.RANK_CANDIDATES, handler)


def generate_copy(context: PipelineContext) -> StageResult:
    """调用真实文案服务并保存结构化 Listing。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.config import load_dotenv
        from app.generation.text import listing_fallback, optimize_listing
        from app.models import Product
        from app.seed import extract_seed_content

        seed = extract_seed_content(
            current.seed_listing_path.read_text(encoding="utf-8-sig"), current.image_text_language,
        )
        top = [Product(**item) for item in json.loads((current.output_dir / "top10.json").read_text(encoding="utf-8"))]
        # TXT 已包含完整英文标题和五点时直接复用，避免再次调用全量文案模型。
        existing_title = str(seed.get("title") or "").strip()
        raw_bullets = str(seed.get("bullets") or "")
        existing_bullets = [
            re.sub(r"^\s*(?:bullet\s*)?[1-5][.)、:：]\s*", "", line, flags=re.I).strip()
            for line in raw_bullets.splitlines() if line.strip()
        ]
        has_complete_copy = bool(existing_title and len(existing_bullets) >= 5 and all(existing_bullets[:5]))
        if has_complete_copy:
            listing = listing_fallback(seed)
            meta = {"ok": True, "skipped": True, "reason": "source_copy_complete", "fallback": False}
        elif current.service_options.skip_copy or current.service_options.offline:
            listing = listing_fallback(seed)
            meta = {"ok": False, "skipped": True, "fallback": True}
        else:
            listing, meta = optimize_listing(
                load_dotenv(Path(__file__).resolve().parents[2] / ".env"), seed,
                current.asset_guide_path.read_text(encoding="utf-8-sig"), top,
            )
        save_json(current.output_dir / "optimized_listing.json", listing)
        save_json(current.output_dir / "optimized_listing.meta.json", meta)
        issues = []
        if not meta.get("ok") and not meta.get("skipped"):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="COPY_GENERATION_FAILED",
                message=f"文案服务失败：{meta.get('error', '未知错误')}", product_id=current.product_id,
            ))
        return {"listing": listing, "meta": meta}, issues

    return _run_stage(context, StepName.GENERATE_COPY, handler)


def generate_images(context: PipelineContext) -> StageResult:
    """按运行语言选择提示词模板和配置化槽位调用真实生图服务。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.config import load_dotenv
        from app.generation.images import generate_detail_image, image_prompt, load_image_modules
        from app.product_sources import source_route_for_language
        from app.vision.reference_service import ensure_generation_references

        product_copy = current.seed_listing_path.read_text(encoding="utf-8-sig").strip()
        route = source_route_for_language(current.image_text_language)
        template = current.image_prompt_path.read_text(encoding="utf-8-sig")
        modules = load_image_modules(current.image_modules_path)
        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        if current.service_options.skip_images or current.service_options.offline:
            reference_paths = current.reference_images[:3]
        else:
            reference_paths = ensure_generation_references(
                explicit_paths=current.reference_images,
                candidate_file=current.output_dir / "top10.json",
                destination=current.output_dir,
                config=config,
                source=route.source,
            )
        references = [*current.seed_images[:1], *reference_paths]
        save_json(current.output_dir / "image_input_audit.json", {
            "main": str(current.seed_images[0].resolve()) if current.seed_images else None,
            "references": [str(path.resolve()) for path in reference_paths],
            "image_text_language": current.image_text_language.value,
        })
        prompt_dir = current.output_dir / "prompts"
        prompt_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        issues: list[ValidationIssue] = []
        for module in modules:
            prompt = image_prompt(module["brief"], product_copy, template, current.image_text_language)
            (prompt_dir / f"{module['slot']}.txt").write_text(prompt, encoding="utf-8")
            if current.service_options.skip_images or current.service_options.offline:
                result = {"ok": False, "skipped": True, "error": "按运行配置跳过生图"}
            else:
                result = generate_detail_image(
                    config, prompt, current.output_dir / "images" / f"{module['slot']}.jpg",
                    references,
                )
            result["slot"] = module["slot"]
            results.append(result)
            save_json(current.output_dir / f"{module['slot']}.response.json", result)
            if not result.get("ok") and not result.get("skipped"):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="IMAGE_GENERATION_FAILED",
                    message=f"图片槽位 {module['slot']} 生成失败：{result.get('error', '未知错误')}",
                    product_id=current.product_id, field="assets",
                ))
        save_json(current.output_dir / "image_results.json", results)
        return {"images": results, "success_count": sum(bool(item.get("ok")) for item in results)}, issues

    return _run_stage(context, StepName.GENERATE_IMAGES, handler)


def upload_assets(context: PipelineContext) -> StageResult:
    """上传主图和生成图到 OSS，并验证匿名 HTTPS 可访问性。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.assets.oss import upload_pipeline_assets
        from app.config import load_dotenv, oss_is_configured

        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        images = json.loads((current.output_dir / "image_results.json").read_text(encoding="utf-8"))
        if current.service_options.skip_oss or current.service_options.offline:
            result = {"configured": oss_is_configured(config), "skipped": True, "upload_complete": False, "public_access_complete": False}
            save_json(current.output_dir / "oss_assets.json", result)
            return {"assets": result}, []
        if not oss_is_configured(config):
            result = {"configured": False, "upload_complete": False, "public_access_complete": False}
            save_json(current.output_dir / "oss_assets.json", result)
            return {"assets": result}, [ValidationIssue(
                level=IssueLevel.ERROR, code="OSS_NOT_CONFIGURED",
                message="OSS 配置不完整，无法生成平台可访问图片", product_id=current.product_id,
            )]
        result = upload_pipeline_assets(
            config, current.seed_images[0], images, product_id=str(current.product_id),
            input_assets=[item.model_dump(mode="json") for item in current.input_assets],
        )
        save_json(current.output_dir / "oss_assets.json", result)
        issues = [
            ValidationIssue(
                level=IssueLevel.ERROR, code="OSS_UPLOAD_FAILED",
                message=f"图片 {item.get('asset', '未知')} 上传失败：{item.get('error', '未知错误')}",
                product_id=current.product_id, field="assets",
            )
            for item in result.get("issues", [])
        ]
        if not result.get("public_access_complete") and not issues:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="OSS_PUBLIC_ACCESS_FAILED",
                message="OSS 图片未全部通过匿名 HTTPS 访问校验", product_id=current.product_id, field="assets",
            ))
        return {"assets": result}, issues

    return _run_stage(context, StepName.UPLOAD_ASSETS, handler)


def export_product(context: PipelineContext) -> StageResult:
    """执行旧流水线的单商品模板导出，批次导出仍由 worker 统一生成。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.export.excel import load_product_facts, write_import_draft

        listing = json.loads((current.output_dir / "optimized_listing.json").read_text(encoding="utf-8"))
        images = json.loads((current.output_dir / "image_results.json").read_text(encoding="utf-8"))
        assets = json.loads((current.output_dir / "oss_assets.json").read_text(encoding="utf-8"))
        destination = current.output_dir / "批量导入结果.xlsx"
        audit = write_import_draft(
            destination, listing, images, facts=load_product_facts(current.product_facts_path), asset_bundle=assets,
        )
        save_json(current.output_dir / "import_validation.json", audit)
        issues = [
            ValidationIssue(
                level=IssueLevel.WARNING, code="EXPORT_BLOCKER",
                message=f"导出仍有阻塞项：{blocker}", product_id=current.product_id,
            )
            for blocker in audit.get("blockers", [])
        ]
        return {"path": str(destination.resolve()), "audit": audit}, issues

    return _run_stage(context, StepName.EXPORT_PRODUCT, handler)
