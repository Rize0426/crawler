"""可独立调用且支持幂等复用的商品流水线阶段。

当前模块先提供稳定的阶段协议、输入校验和 manifest 复用。现有生成逻辑可逐步迁入
对应 handler，不改变 API/worker 调用接口。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

from app.domain.contracts import IssueLevel, ProductDraft, StageResult, StepName, StepStatus, ValidationIssue
from app.io_utils import save_json
from app.pipeline.context import PipelineContext
from app.generation.profiles import image_profile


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
        "product_source": context.product_source.value,
        "image_text_language": context.image_text_language.value,
        "template_key": context.template_key,
        "image_strategy": image_profile(context.template_key, context.image_text_language).version,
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
            BROWSER_SEARCH_PAGES_PER_QUERY,
            BROWSER_SEARCH_QUERY_LIMIT,
            ProductSearchRequest,
            ProductSourceKind,
            TaobaoCollectionError,
            default_adapters,
            ensure_taobao_search_succeeded,
            source_route_for_language,
            source_route_for_source,
        )
        from app.product_utils import normalize_product
        from app.pipeline.retrieval_seed import RetrievalSeedError, resolve_retrieval_seed
        from app.pipeline.search import (
            build_search_queries, dedupe_products,
            fetch_es_candidates, is_digital_product,
            needs_browser_fallback, strict_relevance,
        )
        from app.product_sources.amazon.cli import run_browser_collection
        from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible

        issues: list[ValidationIssue] = []
        product_source = getattr(current, "product_source", None)
        route = (
            source_route_for_source(product_source)
            if product_source is not None
            else source_route_for_language(current.image_text_language)
        )
        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        try:
            retrieval_seed = resolve_retrieval_seed(current, route, config)
        except RetrievalSeedError as error:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="RETRIEVAL_QUERY_UNAVAILABLE",
                message=str(error), product_id=current.product_id, field="listing",
            ))
            return {"source": route.source.value, "queries": []}, issues
        core_phrase = str(retrieval_seed["core_phrase"])
        retrieval_title = str(retrieval_seed["title"])
        retrieval_search_terms = str(retrieval_seed.get("search_terms") or "")
        queries = build_search_queries(core_phrase, retrieval_title, route.language)
        intent = RetrievalIntent.from_listing(
            core_phrase, retrieval_title, retrieval_search_terms, route.language,
        )
        queries = list(dict.fromkeys([*queries, *intent.queries()]))[:12]
        browser_queries = queries[:BROWSER_SEARCH_QUERY_LIMIT]
        seed_is_digital = is_digital_product(" ".join((
            current.seed_listing_path.read_text(encoding="utf-8-sig"),
            retrieval_title, retrieval_search_terms,
        )))
        es_raw: list[dict[str, Any]] = []
        query_audit: list[dict[str, Any]] = []
        if route.source == ProductSourceKind.AMAZON and not current.service_options.offline:
            for query in queries:
                started_at = datetime.now().astimezone().isoformat()
                try:
                    found = fetch_es_candidates(configured_es_url(config), query)
                    es_raw.extend(found)
                    query_audit.append({
                        "source": "amazon_es", "query": query, "started_at": started_at,
                        "finished_at": datetime.now().astimezone().isoformat(), "count": len(found),
                        "status": "success", "error": None,
                    })
                except Exception as error:
                    query_audit.append({
                        "source": "amazon_es", "query": query, "started_at": started_at,
                        "finished_at": datetime.now().astimezone().isoformat(), "count": 0,
                        "status": "failed", "error": str(error)[:500],
                    })
            if query_audit and not any(item["status"] == "success" for item in query_audit):
                issues.append(ValidationIssue(
                    level=IssueLevel.WARNING, code="ES_COLLECTION_FAILED",
                    message="所有内网候选查询均失败，详见查询级审计", product_id=current.product_id,
                ))
        eligible = lambda item: candidate_is_eligible(
            item, intent,
            strict_match=lambda candidate, query: strict_relevance(
                candidate, query, seed_is_digital=seed_is_digital, language=route.language,
            ),
        )
        es_relevant = [item for item in es_raw if eligible(item)]
        browser_relevant: list[dict[str, Any]] = []
        browser_source_raw: list[dict[str, Any]] = []
        browser_audits: list[dict[str, Any]] = []
        taobao_collection_failed = False
        if (
            route.source == ProductSourceKind.AMAZON
            and needs_browser_fallback(len(dedupe_products(es_relevant)))
            and not current.service_options.offline
        ):
            try:
                browser_raw, search_audit = run_browser_collection(
                    current.output_dir, browser_queries, details=0,
                    pages=BROWSER_SEARCH_PAGES_PER_QUERY, headed=False,
                )
                browser_audits.append(search_audit)
                browser_source_raw.extend(browser_raw)
                browser_relevant = [item for item in browser_raw if eligible(item)]
            except Exception as error:
                issues.append(ValidationIssue(
                    level=IssueLevel.WARNING, code="BROWSER_COLLECTION_FAILED",
                    message=f"浏览器候选采集失败：{str(error)[:500]}", product_id=current.product_id,
                ))
        # 淘宝来源不访问 Amazon ES，直接使用淘宝 Playwright 搜索/详情适配器。
        if route.source == ProductSourceKind.TAOBAO and not current.service_options.offline:
            adapter = default_adapters()[route.source]
            search_result = adapter.collect_candidates(ProductSearchRequest(
                queries=tuple(browser_queries), output_dir=current.output_dir,
                pages=BROWSER_SEARCH_PAGES_PER_QUERY, headed=False,
            ))
            browser_audits.append(search_result.audit)
            browser_source_raw.extend(search_result.records)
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
                browser_relevant = [item for item in taobao_raw if eligible(item)]

        combined = [item for item in dedupe_products([*es_relevant, *browser_relevant]) if eligible(item)]
        combined.sort(key=lambda item: (
            float(item.get("_retrieval_score") or 0),
            len(normalize_product(item).image_urls),
            int(item.get("commentCount") or 0),
        ), reverse=True)
        if not combined and not taobao_collection_failed:
            issues.append(ValidationIssue(
                level=IssueLevel.WARNING, code="NO_RELEVANT_CANDIDATES",
                message="未采集到满足最低相关性且未命中硬排除词的候选商品", product_id=current.product_id,
            ))
        save_json(current.output_dir / "es_candidates.json", es_raw)
        save_json(current.output_dir / "es_relevant.json", es_relevant)
        save_json(current.output_dir / "browser_audits.json", browser_audits)
        save_json(current.output_dir / "ecom_query_audit.json", query_audit)
        save_json(current.output_dir / "relevant_candidates.json", combined)
        combined_keys = {str(item.get("id") or item.get("asin") or "") for item in combined}
        all_candidates = dedupe_products([*es_raw, *browser_source_raw])
        save_json(current.output_dir / "all_candidates.json", all_candidates)
        save_json(current.output_dir / "rejected_candidates.json", [
            item for item in all_candidates
            if str(item.get("id") or item.get("asin") or "") not in combined_keys
        ])
        save_json(current.output_dir / "retrieval_intent.json", {
            **intent.__dict__, "language": intent.language.value, "queries": intent.queries(),
        })
        return {
            "source": route.source.value, "core_phrase": core_phrase, "queries": queries,
            "retrieval_seed_source": retrieval_seed.get("resolution_source"),
            "es_count": len(es_relevant), "browser_count": len(browser_relevant),
            "combined_count": len(combined),
        }, issues

    return _run_stage(context, StepName.COLLECT_CANDIDATES, handler)


def rank_candidates(context: PipelineContext) -> StageResult:
    """按公开信号、文本和本地图片相似度生成可审计 Top 10。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from dataclasses import asdict
        from app.export.excel import write_top_csv
        from app.config import load_dotenv
        from app.product_sources import TOP_PRODUCT_COUNT, source_route_for_language, source_route_for_source
        from app.product_utils import normalize_product
        from app.pipeline.detail_budget import DetailNavigationBudget
        from app.pipeline.detail_enrichment import enrich_top1_details
        from app.pipeline.ranking import rank_products
        from app.pipeline.retrieval_seed import RetrievalSeedError, resolve_retrieval_seed
        from app.pipeline.search import canonical_key

        issues: list[ValidationIssue] = []
        product_source = getattr(current, "product_source", None)
        route = (
            source_route_for_source(product_source)
            if product_source is not None
            else source_route_for_language(current.image_text_language)
        )
        source = current.output_dir / "relevant_candidates.json"
        raw = json.loads(source.read_text(encoding="utf-8"))
        try:
            retrieval_seed = resolve_retrieval_seed(
                current, route, load_dotenv(Path(__file__).resolve().parents[2] / ".env"),
            )
        except RetrievalSeedError as error:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="RETRIEVAL_QUERY_UNAVAILABLE",
                message=str(error), product_id=current.product_id, field="listing",
            ))
            return {"top_count": 0}, issues
        core_phrase = str(retrieval_seed["core_phrase"])
        retrieval_title = str(retrieval_seed["title"])
        raw_by_key = {
            str(item.get("id") or item.get("asin") or ""): item for item in raw
        }
        ranked = rank_products(
            [normalize_product(item) for item in raw], retrieval_title, core_phrase,
            current.seed_images,
            use_visuals=not current.service_options.skip_visuals and not current.service_options.offline,
            language=route.language,
        )
        reference_candidates: list[dict[str, Any]] = []
        for item in ranked:
            raw_item = raw_by_key.get(item.asin)
            if raw_item is None:
                continue
            reference_candidate = dict(raw_item)
            public_rank_score = float(getattr(item, "_public_rank_score", item.final_score))
            reference_candidate.update({
                "_public_rank_score": public_rank_score,
                "_retrieval_score": public_rank_score,
                "final_score": item.final_score,
                "image_similarity": item.image_similarity,
                "image_similarity_audit": item.image_similarity_audit,
            })
            reference_candidates.append(reference_candidate)
        top = ranked[:TOP_PRODUCT_COUNT]
        detail_budget_audit = DetailNavigationBudget(limit=1).audit()
        if reference_candidates and not current.service_options.offline:
            selected = reference_candidates[0]
            enriched, detail_audit, detail_budget_audit, detail_error = enrich_top1_details(
                selected,
                source=route.source,
                output_dir=current.output_dir,
                headed=False,
            )
            for field in (
                "_public_rank_score", "_retrieval_score", "final_score",
                "image_similarity", "image_similarity_audit",
            ):
                enriched[field] = selected.get(field)
            reference_candidates[0] = enriched
            selected_key = canonical_key(selected)
            raw = [enriched if canonical_key(item) == selected_key else item for item in raw]
            save_json(source, raw)
            if detail_audit is not None:
                audit_path = current.output_dir / "browser_audits.json"
                try:
                    browser_audits = json.loads(audit_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    browser_audits = []
                browser_audits.append(detail_audit)
                save_json(audit_path, browser_audits)
            if detail_error:
                issues.append(ValidationIssue(
                    level=IssueLevel.WARNING, code="DETAIL_COLLECTION_FAILED",
                    message=f"Top1 详情采集失败：{detail_error}", product_id=current.product_id,
                ))

        save_json(current.output_dir / "detail_navigation_audit.json", detail_budget_audit)
        # 生图前由共享视觉语义服务在 Top10 中重新确认 Top1，不能只传公开排名首项。
        save_json(current.output_dir / "reference_candidate_pool.json", reference_candidates[:TOP_PRODUCT_COUNT])
        write_top_csv(top, current.output_dir / "top10_current_public_signals.csv")
        save_json(current.output_dir / "top10.json", [asdict(item) for item in top])
        save_json(current.output_dir / "visual_similarity_audit.json", {
            "feature_version": next((item.image_similarity_feature_version for item in top if item.image_similarity_feature_version), None),
            "seed_images": [str(path.resolve()) for path in current.seed_images],
            "seed_boundary": "PipelineContext.seed_images only",
            "candidates": [
                {"asin": item.asin, "title": item.title, **(item.image_similarity_audit or {})}
                for item in top
            ],
        })
        return {"top_count": len(top), "ranking_file": str((current.output_dir / "top10.json").resolve())}, issues

    return _run_stage(context, StepName.RANK_CANDIDATES, handler)


def generate_copy(context: PipelineContext) -> StageResult:
    """调用真实文案服务并保存结构化 Listing。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.config import load_dotenv
        from app.export.templates import get_platform_template
        from app.generation.text import generation_contract_violations, listing_fallback, optimize_listing
        from app.models import Product
        from app.seed import extract_seed_content

        platform_template = get_platform_template(current.template_key)
        seed = extract_seed_content(
            current.seed_listing_path.read_text(encoding="utf-8-sig"), platform_template.copy_language,
        )
        top = [Product(**item) for item in json.loads((current.output_dir / "top10.json").read_text(encoding="utf-8"))]
        generation_facts = json.loads(current.product_facts_path.read_text(encoding="utf-8-sig"))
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
            source_violations = generation_contract_violations(listing, generation_facts)
            if source_violations and not (current.service_options.skip_copy or current.service_options.offline):
                listing, meta = optimize_listing(
                    load_dotenv(Path(__file__).resolve().parents[2] / ".env"), seed,
                    current.asset_guide_path.read_text(encoding="utf-8-sig"), top, generation_facts,
                    platform_template.copy_language,
                )
        elif current.service_options.skip_copy or current.service_options.offline:
            listing = listing_fallback(seed)
            meta = {"ok": False, "skipped": True, "fallback": True}
        else:
            listing, meta = optimize_listing(
                load_dotenv(Path(__file__).resolve().parents[2] / ".env"), seed,
                current.asset_guide_path.read_text(encoding="utf-8-sig"), top, generation_facts,
                platform_template.copy_language,
            )
        meta = {**meta, "template_key": platform_template.key, "target_language": platform_template.language}
        save_json(current.output_dir / "optimized_listing.json", listing)
        save_json(current.output_dir / "optimized_listing.meta.json", meta)
        issues = []
        if not meta.get("ok") and not meta.get("skipped"):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="COPY_GENERATION_FAILED",
                message=f"文案服务失败：{meta.get('error', '未知错误')}", product_id=current.product_id,
            ))
        contract_violations = generation_contract_violations(listing, generation_facts)
        if contract_violations:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="COPY_CONTRACT_FAILED",
                message="生成合同未通过：" + "；".join(contract_violations),
                product_id=current.product_id, field="listing",
            ))
        return {"listing": listing, "meta": meta}, issues

    return _run_stage(context, StepName.GENERATE_COPY, handler)


def generate_images(context: PipelineContext) -> StageResult:
    """按版本化图片策略生成主图和详情图。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        from app.config import load_dotenv
        from app.generation.images import (
            detail_image_generation_options,
            generate_detail_image,
            generate_product_main_image,
            image_prompt,
            load_image_modules,
            plain_product_main_image_prompt,
            product_main_image_prompt,
        )
        from app.generation.profiles import image_profile
        from app.product_sources import source_route_for_language, source_route_for_source
        from app.vision.reference_service import ensure_generation_references
        from app.vision.generated_subject import FEATURE_SLOT, review_generated_feature_subject

        def report_progress(snapshot: dict[str, object]) -> None:
            if current.cancel_check and current.cancel_check():
                raise RuntimeError("任务已取消")
            if current.progress_callback:
                current.progress_callback(snapshot)

        product_copy = current.seed_listing_path.read_text(encoding="utf-8-sig").strip()
        facts = json.loads(current.product_facts_path.read_text(encoding="utf-8-sig"))
        # Web 批次使用当前确认表单快照；旧 CLI 无此键时才回退到 seed。
        if "generation_product_copy" in facts:
            product_copy = str(facts["generation_product_copy"] or "").strip()
        specification_copy = str(facts.get("specification_copy") or "").strip()
        detail_facts = facts.get("detail_facts") or {}
        product_source = getattr(current, "product_source", None)
        route = (
            source_route_for_source(product_source)
            if product_source is not None
            else source_route_for_language(current.image_text_language)
        )
        template = current.image_prompt_path.read_text(encoding="utf-8-sig")
        modules = load_image_modules(current.image_modules_path)
        profile = image_profile(current.template_key, current.image_text_language, modules=modules)
        requested_slots = [
            slot_spec for slot_spec in profile.slots
            if current.requested_image_slot is None or slot_spec.slot == current.requested_image_slot
        ]
        if current.requested_image_slot and not requested_slots:
            return {}, [ValidationIssue(
                level=IssueLevel.ERROR, code="IMAGE_SLOT_MISSING",
                message=f"图片策略中不存在槽位 {current.requested_image_slot}", product_id=current.product_id,
            )]
        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        detail_options = detail_image_generation_options(route.source, current.image_text_language)
        external_reference_paths: list[Path] = []
        main_slots = {"00_product_main_plain", "00_product_main_text"}
        requires_references = any(slot_spec.slot not in main_slots for slot_spec in requested_slots)
        report_progress({
            "state": "preparing_references" if requires_references else "preparing_inputs",
            "progress": 2,
        })
        if not requires_references:
            reference_paths = []
        elif current.service_options.skip_images or current.service_options.offline:
            reference_paths = current.reference_images[:3]
        else:
            reference_paths = ensure_generation_references(
                explicit_paths=current.reference_images,
                candidate_file=current.output_dir / "reference_candidate_pool.json",
                destination=current.output_dir,
                config=config,
                source=route.source,
                input_images=current.seed_images,
            )
            selection = json.loads((current.output_dir / "reference_selection.json").read_text(encoding="utf-8"))
            external_reference_paths = [
                Path(item["file"])
                for item in selection.get("selected_sources", [])
                if isinstance(item, dict) and item.get("candidate_id") and item.get("url")
            ]
            if not external_reference_paths:
                from app.vision.contracts import ExternalReferenceUnavailable

                raise ExternalReferenceUnavailable("参考图选择结果中没有有效外部商品图片")
            if not reference_paths:
                from app.vision.contracts import ExternalReferenceUnavailable

                raise ExternalReferenceUnavailable("批次生图前没有有效外部商品参考图")
        references = [*current.seed_images[:1], *reference_paths]
        save_json(current.output_dir / "image_input_audit.json", {
            "main": str(current.seed_images[0].resolve()) if current.seed_images else None,
            "request_images": [str(path.resolve()) for path in references],
            "reference_role": "layout_only" if requires_references else "input_main_only",
            "references": [str(path.resolve()) for path in reference_paths],
            "product_source": route.source.value,
            "image_text_language": current.image_text_language.value,
        })
        prompt_dir = current.output_dir / "prompts"
        prompt_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        issues: list[ValidationIssue] = []
        previous_results: dict[str, dict[str, Any]] = {}
        stage_key = idempotency_key(current, StepName.GENERATE_IMAGES)
        manifest_path = current.output_dir / "manifests" / "generate_images.json"
        checkpoint_name = (
            f"generate_images.{current.requested_image_slot}.checkpoint.json"
            if current.requested_image_slot else "generate_images.checkpoint.json"
        )
        checkpoint_path = current.output_dir / "manifests" / checkpoint_name
        saved_path = checkpoint_path if checkpoint_path.is_file() else manifest_path
        if saved_path.is_file():
            try:
                manifest = json.loads(saved_path.read_text(encoding="utf-8"))
                if manifest.get("idempotency_key") == stage_key:
                    previous_results = {
                        str(item.get("slot")): item
                        for item in (
                            (manifest.get("data") or {}).get("images", [])
                            if "data" in manifest else manifest.get("images", [])
                        )
                        if isinstance(item, dict) and item.get("slot")
                    }
            except (OSError, ValueError, TypeError):
                previous_results = {}
        module_by_slot = {str(module["slot"]): module for module in modules}
        title = str(facts.get("title_zh") or facts.get("product_name") or facts.get("title") or "").strip()
        product_name = str(facts.get("product_name") or title).strip()
        product_info = str(facts.get("product_info") or product_copy).strip()

        def checkpoint() -> None:
            save_json(checkpoint_path, {"idempotency_key": stage_key, "images": results})

        def slot_progress(snapshot: dict[str, object], slot: str, completed: int) -> None:
            slot_finished = snapshot.get("state") == "completed"
            report_progress({
                **snapshot,
                "state": "image_generated" if slot_finished else snapshot.get("state"),
                "current_image_slot": slot,
                "completed_image_slots": completed + (1 if slot_finished else 0),
                "total_image_slots": profile.expected_count,
                "progress": int((completed + (1 if slot_finished else 0)) * 100 / max(1, profile.expected_count)),
            })

        for slot_spec in requested_slots:
            slot = slot_spec.slot
            request_scope = f"{stage_key}:{slot}"
            if current.force_image_generation:
                request_scope += f":manual:{current.image_task_attempt}"
            request_key = hashlib.sha256(request_scope.encode("utf-8")).hexdigest()
            previous = previous_results.get(slot)
            if (
                not current.force_image_generation and previous and previous.get("ok")
                and previous.get("output") and Path(str(previous["output"])).is_file()
            ):
                results.append(previous)
                continue
            report_progress({
                "state": "generating",
                "current_image_slot": slot,
                "completed_image_slots": len(results),
                "total_image_slots": profile.expected_count,
                "progress": int(len(results) * 100 / max(1, profile.expected_count)),
            })
            module = module_by_slot.get(slot)
            is_product_main = slot in main_slots
            if is_product_main:
                retry_suffix = f".retry-{current.image_task_attempt}" if current.force_image_generation else ""
                prompt = (
                    plain_product_main_image_prompt(title, product_copy)
                    if slot == "00_product_main_plain" else
                    product_main_image_prompt(title, product_name, product_info, current.image_text_language)
                )
                (prompt_dir / f"{slot}{retry_suffix}.txt").write_text(prompt, encoding="utf-8")
                if current.service_options.skip_images or current.service_options.offline:
                    result = {"ok": False, "skipped": True, "error": "按运行配置跳过生图"}
                elif not current.seed_images:
                    result = {"ok": False, "error": "缺少用户输入主图，无法生成商品主图", "attempts": 0}
                else:
                    result = generate_product_main_image(
                        config, prompt, current.output_dir / "images" / f"{slot}{retry_suffix}.jpg",
                        current.seed_images[0],
                        request_idempotency_key=request_key,
                        progress_callback=lambda snapshot, slot=slot, completed=len(results): slot_progress(snapshot, slot, completed),
                        cancel_check=current.cancel_check,
                    )
                result["slot"] = slot
                results.append(result)
                save_json(current.output_dir / f"{slot}.response.json", result)
                checkpoint()
                if not result.get("ok") and not result.get("skipped"):
                    issues.append(ValidationIssue(
                        level=IssueLevel.ERROR,
                        code=str(result.get("error_code") or "IMAGE_GENERATION_FAILED"),
                        message=f"图片槽位 {slot} 生成失败：{result.get('error', '未知错误')}",
                        product_id=current.product_id, field="assets",
                    ))
                    break
                continue
            if module is None:
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="IMAGE_SLOT_MISSING",
                    message=f"图片策略槽位 {slot} 未找到详情模块配置", product_id=current.product_id,
                ))
                break
            # 当前确认表单的商品尺寸仅补充图四，且不得被解释为包装尺寸。
            specification_options = (
                {"specification_copy": specification_copy}
                if slot == "04_dimensions_specs" else {}
            )
            detail_options_for_slot = (
                {"detail_fact_copy": str(detail_facts.get(slot) or "")}
                if slot in {"02_detail_closeup", "03_features_function"} else {}
            )
            prompt = image_prompt(
                module, product_copy, template, current.image_text_language,
                external_reference_count=len(external_reference_paths),
                component_colors=facts.get("component_colors"),
                sku_count=facts.get("sku_count"),
                **specification_options,
                **detail_options_for_slot,
            )
            retry_suffix = f".retry-{current.image_task_attempt}" if current.force_image_generation else ""
            output_path = current.output_dir / "images" / f"{module['slot']}{retry_suffix}.jpg"
            (prompt_dir / f"{module['slot']}{retry_suffix}.txt").write_text(prompt, encoding="utf-8")
            if current.service_options.skip_images or current.service_options.offline:
                result = {"ok": False, "skipped": True, "error": "按运行配置跳过生图"}
            else:
                feature_review_attempts: list[dict[str, Any]] = []
                regeneration_count = 0
                feature_reference_paths = list(external_reference_paths)
                generation_prompt = prompt
                generation_key = request_key
                generation_output = output_path
                if slot == FEATURE_SLOT:
                    generation_output = output_path.with_name(f"{output_path.stem}.candidate-1{output_path.suffix}")
                result = generate_detail_image(
                    config, generation_prompt, generation_output,
                    references,
                    external_reference_paths=feature_reference_paths,
                    request_idempotency_key=generation_key,
                    progress_callback=lambda snapshot, slot=slot, completed=len(results): slot_progress(snapshot, slot, completed),
                    cancel_check=current.cancel_check,
                    **detail_options,
                )
                if slot == FEATURE_SLOT and result.get("ok") and current.seed_images:
                    audit_dir = current.output_dir / "audits"
                    audit_dir.mkdir(parents=True, exist_ok=True)
                    report_progress({"state": "reviewing_subject", "generation_round": 1})
                    review = review_generated_feature_subject(
                        original_image=current.seed_images[0],
                        generated_image=Path(str(result["output"])),
                        reference_images=feature_reference_paths,
                        config=config,
                        destination=audit_dir / f"{slot}.subject-review.1.json",
                        generation_round=1,
                    )
                    feature_review_attempts.append(review)
                    if not review.get("passed"):
                        regeneration_count = 1
                        report_progress({
                            "state": "regenerating_after_review", "generation_round": 2,
                            "review_reason": review.get("reason"),
                        })
                        # Keep one reference image to retain layout guidance while lowering
                        # the chance that the model treats a reference product as the target.
                        retry_references = feature_reference_paths[:1]
                        retry_prompt = (
                            image_prompt(
                                module, product_copy, template, current.image_text_language,
                                external_reference_count=len(retry_references),
                                component_colors=facts.get("component_colors"),
                                sku_count=facts.get("sku_count"),
                                **specification_options,
                                **detail_options_for_slot,
                            )
                            + "\n【主体复核未通过后的重新生成约束】\n"
                            + "上一轮因目标商品身份或完整性不可信而被拒绝。只允许呈现 @图片1 中的目标商品，完整保留其轮廓、结构、部件、颜色、连接及组装状态。"
                            + "参考图只用于版式，不得复制其商品或任何商品部件；不得添加、替换、融合或重构商品主体。忽略背景和文字对商品身份的影响。\n"
                        )
                        retry_key = hashlib.sha256(f"{request_key}:subject-retry:1".encode("utf-8")).hexdigest()
                        retry_candidate = output_path.with_name(f"{output_path.stem}.candidate-2{output_path.suffix}")
                        (prompt_dir / f"{module['slot']}{retry_suffix}.review-retry.txt").write_text(
                            retry_prompt, encoding="utf-8",
                        )
                        retried = generate_detail_image(
                            config, retry_prompt, retry_candidate,
                            [*current.seed_images[:1], *retry_references],
                            external_reference_paths=retry_references,
                            request_idempotency_key=retry_key,
                            progress_callback=lambda snapshot, slot=slot, completed=len(results): slot_progress(
                                {**snapshot, "generation_round": 2, "review_reason": review.get("reason")}, slot, completed,
                            ),
                            cancel_check=current.cancel_check,
                            **detail_options,
                        )
                        if retried.get("ok"):
                            report_progress({"state": "reviewing_subject_again", "generation_round": 2})
                            second_review = review_generated_feature_subject(
                                original_image=current.seed_images[0],
                                generated_image=Path(str(retried["output"])),
                                reference_images=retry_references,
                                config=config,
                                destination=audit_dir / f"{slot}.subject-review.2.json",
                                generation_round=2,
                            )
                            feature_review_attempts.append(second_review)
                            if second_review.get("passed"):
                                shutil.copy2(Path(str(retried["output"])), output_path)
                                result = retried
                                review = second_review
                            else:
                                review = second_review
                                result = {
                                    **retried, "ok": False, "error_code": "IMAGE_SUBJECT_VALIDATION_FAILED",
                                    "error": f"图三主体复核两轮均未通过：{second_review.get('reason') or '低置信度'}",
                                }
                        else:
                            result = {
                                **retried, "ok": False, "error_code": "IMAGE_SUBJECT_VALIDATION_FAILED",
                                "error": f"图三首轮主体复核未通过，减少参考图后重生失败：{retried.get('error') or '未知错误'}",
                            }
                        save_json(audit_dir / f"{slot}.subject-review.json", {
                            "slot": slot, "passed": bool(review.get("passed")),
                            "model": review.get("model"), "confidence": review.get("confidence"),
                            "reason": review.get("reason"), "regeneration_count": regeneration_count,
                            "reference_images_by_round": [
                                [str(path.resolve()) for path in feature_reference_paths if path.is_file()],
                                [str(path.resolve()) for path in retry_references if path.is_file()],
                            ], "attempts": feature_review_attempts,
                        })
                    else:
                        shutil.copy2(Path(str(result["output"])), output_path)
                        save_json(audit_dir / f"{slot}.subject-review.json", {
                            "slot": slot, "passed": True, "model": review.get("model"),
                            "confidence": review.get("confidence"), "reason": review.get("reason"),
                            "regeneration_count": 0, "attempts": feature_review_attempts,
                        })
                    result["subject_review"] = {
                        key: review.get(key) for key in (
                            "available", "passed", "model", "confidence", "identity_confidence",
                            "subject_completeness", "target_subject_visible", "reference_product_intrusion",
                            "subject_replaced", "reason", "generation_round", "threshold",
                        )
                    }
                    result["subject_review_attempts"] = feature_review_attempts
                    result["regeneration_count"] = regeneration_count
                    if result.get("ok"):
                        result["output"] = str(output_path.resolve())
                    else:
                        result["subject_review_failed"] = True
                elif slot == FEATURE_SLOT and result.get("ok"):
                    audit_dir = current.output_dir / "audits"
                    audit_dir.mkdir(parents=True, exist_ok=True)
                    review = review_generated_feature_subject(
                        original_image=Path(""), generated_image=Path(str(result["output"])),
                        reference_images=feature_reference_paths, config=config,
                        destination=audit_dir / f"{slot}.subject-review.1.json", generation_round=1,
                    )
                    result.update({
                        "ok": False, "error_code": "IMAGE_SUBJECT_VALIDATION_FAILED",
                        "error": "缺少用户原始主图，无法校验图三主体身份",
                        "subject_review": {
                            key: review.get(key) for key in (
                                "available", "passed", "model", "confidence", "identity_confidence",
                                "subject_completeness", "target_subject_visible", "reference_product_intrusion",
                                "subject_replaced", "reason", "generation_round", "threshold",
                            )
                        },
                        "subject_review_attempts": [review], "regeneration_count": 0,
                        "subject_review_failed": True,
                    })
            result["slot"] = slot
            results.append(result)
            save_json(current.output_dir / f"{slot}.response.json", result)
            checkpoint()
            if not result.get("ok") and not result.get("skipped"):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR,
                    code=str(result.get("error_code") or "IMAGE_GENERATION_FAILED"),
                    message=f"图片槽位 {slot} 生成失败：{result.get('error', '未知错误')}"
                    + (
                        f"；主体置信度 {result['subject_review'].get('confidence')}，理由：{result['subject_review'].get('reason')}"
                        if result.get("subject_review_failed") and result.get("subject_review") else ""
                    ),
                    product_id=current.product_id, field="assets",
                ))
                break
        if current.requested_image_slot is None:
            save_json(current.output_dir / "image_results.json", results)
        return {
            "images": results,
            "success_count": sum(bool(item.get("ok")) for item in results),
            "expected_count": profile.expected_count,
            "image_strategy": profile.version,
            "slots": [item.slot for item in profile.slots],
        }, issues

    if context.requested_image_slot:
        data, issues = handler(context)
        status = StepStatus.FAILED if any(issue.level == IssueLevel.ERROR for issue in issues) else StepStatus.SUCCEEDED
        return StageResult(
            step=StepName.GENERATE_IMAGES, status=status,
            idempotency_key=idempotency_key(context, StepName.GENERATE_IMAGES), data=data, issues=issues,
        )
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
    """按当前发布模板导出单商品文件；批次导出仍由 worker 统一生成。"""

    def handler(current: PipelineContext) -> tuple[dict[str, Any], list[ValidationIssue]]:
        if current.template_key == "douyin-miaoshou-v1":
            from app.export.batch_excel import VerifiedAssetUrls, export_batch

            if current.product_draft_path is None or not current.product_draft_path.is_file():
                return {}, [ValidationIssue(
                    level=IssueLevel.ERROR, code="PRODUCT_DRAFT_SNAPSHOT_MISSING",
                    message="妙手单商品导出缺少确认表单快照", product_id=current.product_id,
                )]
            draft = ProductDraft.model_validate_json(current.product_draft_path.read_text(encoding="utf-8"))
            bundle = json.loads((current.output_dir / "oss_assets.json").read_text(encoding="utf-8"))
            uploaded_inputs = bundle.get("all_input_assets") or bundle.get("input_assets") or []
            generated = {
                str(item.get("slot")): str(item.get("public_url"))
                for item in bundle.get("details") or []
                if item.get("slot") and item.get("ok") and item.get("public_reachable") and item.get("public_url")
            }
            sku_by_id = {
                str(item.get("sku_id")): str(item.get("public_url"))
                for item in uploaded_inputs
                if item.get("role") == "sku" and item.get("sku_id")
                and item.get("ok") and item.get("public_reachable") and item.get("public_url")
            }
            verified_assets = VerifiedAssetUrls(
                sku_by_id=sku_by_id, generated_by_slot=generated,
                verified=bool(bundle.get("public_access_complete")),
            )
            report = export_batch(
                str(draft.id), [draft], {str(draft.id): verified_assets}, current.output_dir,
                current.import_template_path, current.import_mapping_path,
                template_key=current.template_key,
            )
            destination = Path(report["artifacts"]["full"])
            issues = [
                ValidationIssue(
                    level=IssueLevel.WARNING, code=str(item.get("code") or "EXPORT_BLOCKER"),
                    message=f"导出仍有阻塞项：{item.get('message', '未知原因')}",
                    product_id=current.product_id, field=item.get("field"), excel_row=item.get("excel_row"),
                )
                for item in report.get("issues", []) if item.get("level") == "error"
            ]
            return {"path": str(destination.resolve()), "audit": report}, issues

        if current.template_key != "amazon-us-v1":
            raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {current.template_key}")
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
