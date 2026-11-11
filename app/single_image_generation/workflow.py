"""编排单图识别、Top1 采集、参考图筛选和六图生成。"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from app.config import configured_es_url, image_api_connection, load_dotenv, validate_service_config
from app.domain.contracts import ImageTextLanguage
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
from app.importers.vision import describe_single_product_image, review_product_candidates, select_generation_references
from app.io_utils import save_json
from app.paths import IMAGE_MODULES_CONFIG, ROOT, image_prompt_path
from app.product_sources import (
    BROWSER_SEARCH_PAGES_PER_QUERY,
    BROWSER_SEARCH_QUERY_LIMIT,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
    TOP_PRODUCT_COUNT,
    default_adapters,
    ensure_taobao_search_succeeded,
    source_route_for_language,
    source_route_for_source,
)
from app.product_utils import normalize_product
from app.vision.candidate_retrieval import (
    RetrievalIntent,
    candidate_eligibility_decision,
    candidate_relevance_score,
    reference_search_queries,
)
from app.vision.candidate_semantics import review_candidate_thumbnails
from app.vision.contracts import ExternalReferenceUnavailable
from app.vision.reference_download import (
    REFERENCE_COUNT,
    amazon_original_image_url as _shared_amazon_original_image_url,
    average_hash as _shared_average_hash,
    download_reference_candidates as _shared_download_reference_candidates,
    download_single_reference_candidate as _shared_download_single_reference_candidate,
    download_single_reference_candidate as _download_single_reference_candidate,
    select_top_candidate_by_thumbnail as _shared_select_top_candidate_by_thumbnail,
    select_diverse_reference_indices as _shared_select_diverse_reference_indices,
)
from app.validation import raise_for_startup_errors
from app.pipeline.ranking import rank_products
from app.pipeline.search import dedupe_products, fetch_es_candidates, strict_relevance
from app.product_sources.amazon.cli import run_browser_collection

SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_INPUT_DIR = ROOT / "resources" / "single-image-input"
DEFAULT_OUTPUT_ROOT = ROOT / "output" / "single-image"
REVIEW_SHORTLIST_COUNT = TOP_PRODUCT_COUNT


def single_main_template_fields(title: str, name: str, language: ImageTextLanguage | str) -> dict[str, Any]:
    """Use the shared renderer without inventing material, colors or dimensions."""
    return {
        "language": ImageTextLanguage(language).value,
        "main_image_title": title,
        "main_image_subtitle": name if name != title else "",
        "material": "", "component_colors": [], "dimensions_mm": [],
    }


def _source_display_name(source: ProductSourceKind | str) -> str:
    """把内部数据源枚举转换为用户可理解的商店名称。"""

    labels = {
        ProductSourceKind.AMAZON: "亚马逊商店",
        ProductSourceKind.TAOBAO: "淘宝商店",
    }
    return labels[ProductSourceKind(source)]


def resolve_input_image(input_value: str = "") -> Path:
    """解析显式图片或默认目录，并要求本次任务恰好只有一张输入图。"""

    path = Path(input_value).expanduser() if input_value else DEFAULT_INPUT_DIR
    if not path.is_absolute():
        path = ROOT / path
    path = path.resolve()
    if path.is_file():
        if path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
            raise ValueError(f"不支持的输入图片格式：{path.suffix}")
        return path
    if not path.is_dir():
        raise FileNotFoundError(f"单图输入目录不存在：{path}")
    images = sorted(
        item for item in path.iterdir()
        if item.is_file() and item.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
    )
    if len(images) != 1:
        raise ValueError(f"单图输入目录必须恰好包含 1 张图片，当前找到 {len(images)} 张：{path}")
    return images[0]


def _candidate_key(raw: dict[str, Any]) -> str:
    """返回候选的稳定键，避免详情合并和参考图轮换重复处理同一商品。"""

    return str(raw.get("id") or raw.get("asin") or raw.get("url") or "").strip()


def _merge_enriched_candidates(
    records: list[dict[str, Any]], enriched: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """将详情页结果合并回原排名候选，并保留检索/复核字段。"""

    by_key = {_candidate_key(item): dict(item) for item in enriched if _candidate_key(item)}
    merged: list[dict[str, Any]] = []
    for item in records:
        key = _candidate_key(item)
        updated = by_key.get(key)
        if updated is None:
            merged.append(item)
            continue
        # 详情采集器通常复制原字典，但显式恢复内部排序字段，兼容外部适配器。
        for field in (
            "_retrieval_score", "_public_rank_score", "_reference_review_score", "_reference_review",
            "_reference_composite_score", "_reference_visual_score", "_reference_semantic_review",
            "_top1_selection_mode",
            "_reference_fallback_reason",
            "_reference_verified_image", "_reference_image_cache",
        ):
            if field in item and field not in updated:
                updated[field] = item[field]
        merged.append(updated)
    return merged


def _description_queries(
    description: dict[str, Any],
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[str]:
    """合并精确与参考型检索词，保留所有高价值同义查询。"""
    return RetrievalIntent.from_description(description, language).queries()


def _broad_relevance(
    raw: dict[str, Any], queries: list[str], hard_exclusions: list[str],
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> bool:
    """保留至少命中一半品类词的近似候选，后续交给 LLM 视觉复核。"""
    import re
    searchable = " ".join([
        str(raw.get("title") or ""), str(raw.get("summary") or ""),
        " ".join(str(value) for value in raw.get("categories", []) if value),
    ]).lower().replace("-", " ")
    if any(str(term).lower() in searchable for term in hard_exclusions if str(term).strip()):
        return False
    language = ImageTextLanguage(language)
    for query in queries:
        tokens = (
            list(dict.fromkeys(re.findall(r"[\u3400-\u9fff]{2,}", query)))
            if language == ImageTextLanguage.ZH_CN
            else list(dict.fromkeys(re.findall(r"[a-z0-9]+", query.lower().replace("-", " "))))
        )
        if language == ImageTextLanguage.ZH_CN:
            compact = re.sub(r"\s+", "", searchable)
            if tokens and sum(token in compact for token in tokens) >= max(1, len(tokens) // 2):
                return True
            continue
        matched = sum(bool(re.search(rf"\b{re.escape(token)}\b", searchable)) for token in tokens)
        if tokens and matched >= max(1, len(tokens) // 2):
            return True
    discoveries = raw.get("discoveries")
    if isinstance(discoveries, list):
        return any(int(item.get("position") or 999) <= 20 for item in discoveries if isinstance(item, dict))
    return False


def _candidate_retrieval_score(
    raw: dict[str, Any], description: dict[str, Any], queries: list[str],
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> float:
    """按检索词覆盖、必须特征和 Amazon 搜索位置计算候选召回分。"""
    searchable = " ".join([
        str(raw.get("title") or ""), str(raw.get("summary") or ""),
        " ".join(str(value) for value in raw.get("categories", []) if value),
    ]).lower().replace("-", " ")
    language = ImageTextLanguage(language)
    route = source_route_for_language(language)
    query_score = candidate_relevance_score(
        raw,
        RetrievalIntent(core_queries=tuple(queries), language=language),
    )
    must_terms = description.get(route.must_have_terms_field)
    must_terms = [str(value).lower() for value in must_terms] if isinstance(must_terms, list) else []
    generic_terms = {
        "sci", "fi", "miniature", "miniatures", "model", "models", "tabletop", "gaming",
        "terrain", "wargaming", "printed", "plastic", "product", "item",
    }
    if not must_terms:
        must_terms = [
            token for token in re.findall(
                r"[\u3400-\u9fff]{2,}" if language == ImageTextLanguage.ZH_CN else r"[a-z0-9]+",
                str(description.get(route.search_keyword_field) or "").lower(),
            )
            if token not in generic_terms
        ]
    must_score = candidate_relevance_score(
        raw,
        RetrievalIntent(must_have_terms=tuple(must_terms), language=language),
    ) if must_terms else 0.0
    discoveries = raw.get("discoveries")
    positions = [int(item.get("position") or 999) for item in discoveries if isinstance(item, dict)] if isinstance(discoveries, list) else []
    discovery_score = 1 / max(min(positions), 1) if positions else 0.0
    image_score = 1.0 if normalize_product(raw).image_urls else 0.0
    return 0.45 * query_score + 0.35 * must_score + 0.15 * discovery_score + 0.05 * image_score


def _candidate_shortlist(
    records: list[dict[str, Any]], description: dict[str, Any], queries: list[str], *,
    limit: int = REVIEW_SHORTLIST_COUNT,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[dict[str, Any]]:
    """合并严格与近似候选，按召回价值排序后保留 LLM 复核短名单。"""
    intent = RetrievalIntent.from_description(description, language)
    intent = replace(
        intent,
        synonym_queries=tuple(dict.fromkeys((*intent.synonym_queries, *queries))),
    )
    route = source_route_for_language(language)
    selected: list[dict[str, Any]] = []
    for item in dedupe_products(records):
        decision = candidate_eligibility_decision(
            item, intent,
            strict_match=lambda candidate, query: strict_relevance(candidate, query, language=language),
            allow_discovery_fallback=True,
        )
        item["_eligibility_audit"] = decision
        if not decision["eligible"]:
            continue
        if any(strict_relevance(item, query, language=language) for query in queries) or _broad_relevance(
            item, queries, list(intent.hard_exclusions), language,
        ):
            candidate = dict(item)
            candidate["_query_relevance_score"] = round(
                _candidate_retrieval_score(item, description, queries, language), 6,
            )
            selected.append(candidate)
        else:
            item["_eligibility_audit"] = {
                **decision,
                "eligible": False,
                "reason": "broad_relevance_failed",
            }
    if not selected:
        return []
    title = str(description.get(route.title_field) or queries[0]).strip()
    core_phrase = str(description.get(route.search_keyword_field) or queries[0]).strip()
    public_ranked = rank_products(
        [normalize_product(item) for item in selected], title, core_phrase, [],
        use_visuals=False, language=language,
    )
    public_by_key = {item.asin: item for item in public_ranked}
    for candidate in selected:
        public = public_by_key.get(_candidate_key(candidate))
        query_score = float(candidate.get("_query_relevance_score") or 0)
        if public is None:
            candidate["_retrieval_score"] = round(query_score, 6)
            continue
        candidate["_hot_score"] = round(public.hot_score, 6)
        candidate["_text_similarity"] = round(public.text_similarity, 6)
        # 公开热度/相似度排序为主，同时保留多关键词与必须特征的召回分。
        candidate["_retrieval_score"] = round(0.7 * public.final_score + 0.3 * query_score, 6)
    return sorted(selected, key=lambda item: float(item.get("_retrieval_score") or 0), reverse=True)[:limit]


def _review_candidates(
    records: list[dict[str, Any]], description: dict[str, Any],
    output_dir: Path, config: dict[str, str] | None, source: str,
) -> list[dict[str, Any]]:
    """先按公开信号排序，再让 LLM 复核最可能的同类商品。"""
    if not records:
        return []
    if config is None:
        return records
    approved, audit = review_product_candidates(
        records, description, config, max_candidates=TOP_PRODUCT_COUNT,
    )
    audit["candidates"] = [
        {"asin": str(item.get("id") or item.get("asin") or ""), "title": str(item.get("title") or ""),
         "url": str(item.get("url") or ""), "retrieval_score": item.get("_retrieval_score")}
        for item in records
    ]
    save_json(output_dir / f"{source}_llm_review.json", audit)
    return approved


def collect_top_product(
    description: dict[str, Any],
    input_image: Path,
    output_dir: Path,
    *,
    es_url: str,
    config: dict[str, str] | None = None,
    headed: bool = False,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
    product_source: ProductSourceKind | str | None = None,
) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    """按显式来源采集商品；来源检索语言与图片文案语言彼此独立。"""
    from app.config import external_references_enabled

    if not external_references_enabled(config or {}):
        return {"_references_disabled": True, "_reference_fallback_reason": "external_references_disabled"}, "input_main_only", []

    language = ImageTextLanguage(image_text_language)
    route = (
        source_route_for_source(product_source)
        if product_source is not None
        else source_route_for_language(language)
    )
    retrieval_language = route.language
    core_phrase = str(description[route.search_keyword_field]).strip()
    llm_queries = _description_queries(description, retrieval_language)
    intent = RetrievalIntent.from_description(description, retrieval_language)
    queries = reference_search_queries(
        llm_queries, next(iter(intent.scenario_queries), ""), limit=BROWSER_SEARCH_QUERY_LIMIT,
        core_phrase=core_phrase, alternate_queries=list(intent.synonym_queries),
    )
    audits: list[dict[str, Any]] = []

    indexed: list[dict[str, Any]] = []
    ecom_query_audit: list[dict[str, Any]] = []
    if route.source == ProductSourceKind.AMAZON and es_url:
        for query in llm_queries:
            started_at = datetime.now().astimezone().isoformat()
            try:
                found = fetch_es_candidates(es_url, query)
                indexed.extend(found)
                ecom_query_audit.append({
                    "source": "amazon_es", "query": query, "level": "core_or_alternative",
                    "started_at": started_at, "finished_at": datetime.now().astimezone().isoformat(),
                    "count": len(found), "status": "success", "error": None,
                })
            except Exception as error:
                ecom_query_audit.append({
                    "source": "amazon_es", "query": query, "level": "core_or_alternative",
                    "started_at": started_at, "finished_at": datetime.now().astimezone().isoformat(),
                    "count": 0, "status": "failed", "error": str(error)[:500],
                })
    indexed = dedupe_products(indexed)
    candidate_pool_size = len(indexed)
    save_json(output_dir / "ecom_query_audit.json", ecom_query_audit)
    preliminary = _candidate_shortlist(indexed, description, llm_queries, language=retrieval_language)
    save_json(output_dir / "ecom_shortlist.json", preliminary)
    selected_keys = {_candidate_key(item) for item in preliminary}
    save_json(output_dir / "all_candidates.json", indexed)
    save_json(output_dir / "rejected_candidates.json", [item for item in indexed if _candidate_key(item) not in selected_keys])
    records = _review_candidates(preliminary, description, output_dir, config, "ecom")
    source = "ecom_amazon" if route.source == ProductSourceKind.AMAZON else "taobao"
    save_json(output_dir / "ecom_candidates.json", indexed)
    save_json(output_dir / "ecom_approved.json", records)

    if not records and route.source == ProductSourceKind.AMAZON:
        source = "local_browser"
        records, audit = run_browser_collection(
            output_dir, queries, details=0, pages=BROWSER_SEARCH_PAGES_PER_QUERY, headed=headed,
        )
        audits.append(audit)
        records = dedupe_products(records)
        candidate_pool_size = len(records)
        preliminary = _candidate_shortlist(records, description, llm_queries, language=retrieval_language)
        save_json(output_dir / "browser_shortlist.json", preliminary)
        selected_keys = {_candidate_key(item) for item in preliminary}
        save_json(
            output_dir / "browser_rejected_candidates.json",
            [item for item in records if _candidate_key(item) not in selected_keys],
        )
        records = _review_candidates(preliminary, description, output_dir, config, "browser")
    elif not records and route.source == ProductSourceKind.TAOBAO:
        adapter = default_adapters()[route.source]
        search_result = adapter.collect_candidates(ProductSearchRequest(
            queries=tuple(queries), output_dir=output_dir,
            pages=BROWSER_SEARCH_PAGES_PER_QUERY, headed=headed,
        ))
        audits.append(search_result.audit)
        # 淘宝门禁和采集异常必须先落盘并中止，不能进入“未找到商品”分支。
        save_json(output_dir / "collection_audits.json", audits)
        ensure_taobao_search_succeeded(search_result.audit)
        records = dedupe_products(search_result.records)
        candidate_pool_size = len(records)
        preliminary = _candidate_shortlist(records, description, llm_queries, language=retrieval_language)
        save_json(output_dir / "taobao_candidates.json", records)
        save_json(output_dir / "taobao_shortlist.json", preliminary)
        selected_keys = {_candidate_key(item) for item in preliminary}
        save_json(
            output_dir / "taobao_rejected_candidates.json",
            [item for item in records if _candidate_key(item) not in selected_keys],
        )
        records = _review_candidates(preliminary, description, output_dir, config, "taobao")
    if not records:
        # 采集器已经返回脱敏审计；即使没有候选，也要先落盘浏览器启动、验证码或超时原因。
        save_json(output_dir / "collection_audits.json", audits)
        save_json(output_dir / "reference_downloads.json", {
            "attempted_candidates": [], "valid_external_image_count": 0,
            "target_count": REFERENCE_COUNT, "selected_images": [],
            "candidate_pool_size": candidate_pool_size,
            "failures": [{"reason": "no_eligible_product_candidates", "query": core_phrase}],
        })
        source_name = _source_display_name(route.source)
        raise ExternalReferenceUnavailable(f"{source_name}未找到经文本及候选复核的同类商品：{core_phrase}")

    if any(item.get("_reference_review_score") is not None for item in records):
        records.sort(key=lambda item: float(item.get("_reference_review_score") or 0), reverse=True)
    else:
        records.sort(key=lambda item: float(item.get("_retrieval_score") or 0), reverse=True)
    records = records[:TOP_PRODUCT_COUNT]
    for candidate in records:
        candidate.setdefault("_public_rank_score", float(candidate.get("_retrieval_score") or 0))
    save_json(output_dir / "top10_candidates.json", records)

    # 搜索卡片阶段每件商品最多取一张缩略图；生产配置存在时必须先做主体语义复核。
    semantic_reviewer = None
    config = config or {}
    from app.config import reference_review_available

    if reference_review_available(config or {}):
        semantic_reviewer = lambda candidates: review_candidate_thumbnails(
            input_images=[input_image],
            candidates=candidates,
            description=description,
            config=config,
            destination=output_dir / "top10_thumbnails",
        )
    from app.vision.reference_service import select_reference_top

    intent = RetrievalIntent.from_description(description, retrieval_language)
    raw_top = select_reference_top(
        records, [input_image], output_dir / "top10_thumbnails",
        source=route.source,
        intent={**intent.__dict__, "language": intent.language.value},
        semantic_reviewer=semantic_reviewer,
        download_one=_download_single_reference_candidate,
        selector=_shared_select_top_candidate_by_thumbnail,
    )

    # 只有最终 Top1 可以访问详情页；任一终态（含启动失败或门禁）都不会在本轮重试。
    if (
        len(set(normalize_product(raw_top).image_urls)) < REFERENCE_COUNT
        and str(raw_top.get("detail_status") or "not_attempted") == "not_attempted"
    ):
        detail_input = output_dir / "top1_detail_input.json"
        save_json(detail_input, [raw_top])
        try:
            if route.source == ProductSourceKind.AMAZON:
                enriched, audit = run_browser_collection(
                    output_dir, queries, products_in=detail_input,
                    details=1, pages=1, headed=headed,
                )
            else:
                adapter = default_adapters()[route.source]
                detail_result = adapter.enrich_details(ProductDetailRequest(
                    records=(raw_top,), output_dir=output_dir,
                    limit=1, headed=headed,
                ))
                enriched, audit = detail_result.records, detail_result.audit
        except Exception as error:
            raw_top["detail_status"] = "error"
            enriched = []
            audit = {"operation": "detail", "error": str(error)[:500]}
        audits.append(audit)
        if enriched:
            raw_top = _merge_enriched_candidates([raw_top], enriched)[0]

    # 保留单项候选池字段兼容任务断点快照，但后续下载只能读取这个 Top1。
    raw_top["_reference_candidate_pool"] = [
        {key: value for key, value in raw_top.items() if key != "_reference_candidate_pool"}
    ]
    top = normalize_product(raw_top)
    intent = RetrievalIntent.from_description(description, retrieval_language)
    intent = replace(
        intent, synonym_queries=tuple(dict.fromkeys((*intent.synonym_queries, *llm_queries))),
    )
    raw_top["_retrieval_intent"] = {
        "category_hypotheses": intent.category_hypotheses,
        "must_have_terms": intent.must_have_terms,
        "optional_terms": intent.optional_terms,
        "hard_exclusions": intent.hard_exclusions,
        "approximate_reference_categories": intent.approximate_reference_categories,
        "core_queries": intent.core_queries,
        "synonym_queries": intent.synonym_queries,
        "scenario_queries": intent.scenario_queries,
        "language": intent.language,
    }

    save_json(output_dir / "top1.json", {
        **asdict(top), "source": source,
        "selection_mode": raw_top.get("_top1_selection_mode", "public_rank_fallback"),
        "public_rank_score": raw_top.get("_public_rank_score"),
        "reference_composite_score": raw_top.get("_reference_composite_score"),
        "reference_visual_score": raw_top.get("_reference_visual_score"),
        "reference_semantic_review": raw_top.get("_reference_semantic_review"),
        "reference_review_score": raw_top.get("_reference_review_score"),
        "reference_review": raw_top.get("_reference_review"),
        "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
        "reference_selected_images": raw_top.get("_reference_selected_images", []),
    })
    save_json(output_dir / "collection_audits.json", audits)
    return raw_top, source, audits


def download_reference_candidates(
    raw_top: dict[str, Any],
    destination: Path,
    *,
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    input_images: list[Path] | None = None,
    supplement_reviewer=None,
) -> list[Path]:
    """兼容入口，委托给单图与批次共用的外部参考下载服务。"""

    return _shared_download_reference_candidates(
        raw_top, destination, source=source, input_images=input_images,
        download_one=_download_single_reference_candidate,
        supplement_reviewer=supplement_reviewer,
    )


def _download_single_reference_candidate(
    raw_top: dict[str, Any], destination: Path, source_kind: ProductSourceKind,
) -> dict[str, Any]:
    """兼容测试和旧调用方的单候选适配，实际实现位于公共参考图层。"""

    return _shared_download_single_reference_candidate(raw_top, destination, source_kind)


def _amazon_original_image_url(url: str) -> str:
    """移除 Amazon 缩略图尺寸修饰符，优先请求原始分辨率图片。"""
    return _shared_amazon_original_image_url(url)


def _average_hash(image: Image.Image) -> int:
    """计算轻量感知哈希，用于识别同图不同尺寸或轻微压缩版本。"""
    return _shared_average_hash(image)


def _select_diverse_reference_indices(paths: list[Path], count: int) -> list[int]:
    """视觉服务不可用时按清晰度和感知差异选择互补参考图。"""
    return _shared_select_diverse_reference_indices(paths, count)


def run_single_image_generation(
    input_value: str = "",
    *,
    output_dir: Path | None = None,
    headed: bool = False,
    skip_images: bool = False,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
    product_source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    product_title: str = "",
    product_name: str = "",
    product_info: str = "",
) -> dict[str, Any]:
    """执行单图入口，并将全部判断依据和本地图片写入独立运行目录。"""

    language = ImageTextLanguage(image_text_language)
    source_kind = ProductSourceKind(product_source)
    route = source_route_for_source(source_kind)
    product_title = str(product_title or "").strip()
    product_name = str(product_name or "").strip()
    product_info = str(product_info or "").strip()
    started = datetime.now().astimezone()
    destination = output_dir or DEFAULT_OUTPUT_ROOT / f"run-{started:%Y%m%d-%H%M%S}"
    destination.mkdir(parents=True, exist_ok=False)
    config = load_dotenv(ROOT / ".env")
    from app.config import unified_preparation_enabled

    preflight = validate_service_config(
        config,
        require_text=not unified_preparation_enabled(config),
        require_image=not skip_images,
        require_oss=False,
        require_vision=True,
    )
    save_json(destination / "preflight.json", preflight)
    raise_for_startup_errors(preflight)

    input_image = resolve_input_image(input_value)
    input_snapshot = destination / "input" / input_image.name
    input_snapshot.parent.mkdir()
    shutil.copy2(input_image, input_snapshot)
    print(f"[1/5] 识别输入单图：{input_image.name}", flush=True)
    description = describe_single_product_image(
        input_image,
        config,
        language,
        product_source=source_kind,
        product_title=product_title,
        product_name=product_name,
        product_info=product_info,
    )
    save_json(destination / "product_description.json", description)

    print(f"[2/5] 从 {route.source.value} 选择 Top1 商品", flush=True)
    raw_top, source, audits = collect_top_product(
        description,
        input_image,
        destination,
        es_url=configured_es_url(config),
        config=config,
        headed=headed,
        image_text_language=language,
        product_source=source_kind,
    )

    print("[3/5] 下载并识图筛选 3 张生图参考图", flush=True)
    from app.vision.reference_service import reference_supplement_reviewer

    candidates = download_reference_candidates(
        raw_top, destination / "reference_candidates", source=route.source, input_images=[input_image],
        supplement_reviewer=reference_supplement_reviewer(
            raw_top, [input_image], config, destination / "reference_gallery_review",
        ),
    )
    # 下载阶段只能读取已选 Top1；重新落盘实际通过校验的同商品参考图。
    selected_top = normalize_product(raw_top)
    save_json(destination / "top1.json", {
        **asdict(selected_top), "source": source,
        "selection_mode": raw_top.get("_top1_selection_mode", "public_rank_fallback"),
        "public_rank_score": raw_top.get("_public_rank_score"),
        "reference_review_score": raw_top.get("_reference_review_score"),
        "reference_review": raw_top.get("_reference_review"),
        "reference_semantic_review": raw_top.get("_reference_semantic_review"),
        "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
        "reference_selected_images": raw_top.get("_reference_selected_images", []),
    })
    try:
        selection = select_generation_references(candidates, config, count=REFERENCE_COUNT)
        selection.setdefault("selection_mode", "local_role_classification")
    except Exception as error:
        selection = {
            "selected_indices": _select_diverse_reference_indices(candidates, REFERENCE_COUNT),
            "selection_mode": "local_visual_diversity_fallback",
            "warnings": [f"参考图角色筛选不可用，已按清晰度和视觉差异降级：{str(error)[:300]}"],
        }
    selected = [candidates[index - 1] for index in selection["selected_indices"]]
    selection["selected_files"] = [str(path.resolve()) for path in selected]
    source_by_file = {
        item.get("file"): item for item in raw_top.get("_reference_selected_images", [])
        if isinstance(item, dict) and item.get("file")
    }
    selected_sources = [source_by_file[str(path.resolve())] for path in selected if str(path.resolve()) in source_by_file]
    selection["selected_sources"] = selected_sources
    save_json(destination / "reference_selection.json", selection)
    save_json(destination / "top1.json", {
        **asdict(selected_top), "source": source,
        "selection_mode": raw_top.get("_top1_selection_mode", "public_rank_fallback"),
        "public_rank_score": raw_top.get("_public_rank_score"),
        "reference_review_score": raw_top.get("_reference_review_score"),
        "reference_review": raw_top.get("_reference_review"),
        "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
        "reference_selected_images": selected_sources,
        "reference_composite_score": raw_top.get("_reference_composite_score"),
        "reference_visual_score": raw_top.get("_reference_visual_score"),
        "valid_reference_image_count": len(selected_sources),
    })

    print("[4/5] 生成两张商品主图和四张详情图", flush=True)
    prompt_template = image_prompt_path(language, source_kind).read_text(encoding="utf-8-sig")
    modules = [
        {"slot": PRODUCT_MAIN_PLAIN_SLOT},
        {"slot": PRODUCT_MAIN_TEXT_SLOT},
        *load_image_modules(IMAGE_MODULES_CONFIG),
    ]
    prompt_dir = destination / "prompts"
    prompt_dir.mkdir()
    results: list[dict[str, Any]] = []
    references = [input_image, *selected]
    resolved_title = str(description.get("image_title") or product_title or description[route.title_field]).strip()
    resolved_name = str(description.get("product_name") or product_name or resolved_title).strip()
    resolved_info = str(
        description.get("product_info") or product_info or description[route.product_description_field]
    ).strip()
    product_copy = compose_product_copy(resolved_title, resolved_name, resolved_info, language)
    from app.generation.detail_content import detail_sources_from_fields, prepare_detail_content_plan

    detail_sources = detail_sources_from_fields({"attributes": product_info})
    if isinstance(description.get("_preparation"), dict):
        detail_sources = description["_detail_sources"]
    detail_options = detail_image_generation_options(source_kind, language)
    for module in modules:
        slot = module["slot"]
        is_product_main = slot in PRODUCT_MAIN_SLOTS
        slot_copy_options = {}
        if slot in detail_sources:
            slot_copy_options = {
                "detail_fact_copy": detail_sources[slot],
                "detail_content_plan": prepare_detail_content_plan(
                    sources=detail_sources, input_images=[input_image],
                    language=language, config=config, destination=destination, offline=skip_images,
                    prepared_bundle=description.get("_preparation"),
                ),
            }
        prompt = (
            (
                plain_product_main_image_prompt(
                    resolved_title, product_copy,
                )
                if slot == PRODUCT_MAIN_PLAIN_SLOT
                else product_main_image_prompt(
                    resolved_title, resolved_name, resolved_info, language,
                )
            )
            if is_product_main
            else image_prompt(
                module, product_copy, prompt_template, language,
                external_reference_count=len(selected),
                **slot_copy_options,
            )
        )
        (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
        result = (
            {"ok": False, "skipped": True, "error": "由 --skip-images 跳过生图请求"}
            if skip_images
            else (
                generate_local_product_main_image(
                    destination / "images" / f"{slot}.jpg", input_image,
                    slot=slot, product_title=resolved_title, product_name=resolved_name,
                    **({"template_fields": single_main_template_fields(resolved_title, resolved_name, language)}
                       if slot == PRODUCT_MAIN_TEXT_SLOT else {}),
                )
                if is_product_main
                else generate_detail_image(
                    config,
                    prompt,
                    destination / "images" / f"{slot}.jpg",
                    references,
                    external_reference_paths=selected,
                    **detail_options,
                )
            )
        )
        result["slot"] = slot
        results.append(result)
        save_json(destination / f"{slot}.response.json", result)
        if not result.get("ok") and not result.get("skipped"):
            raise RuntimeError(f"图片槽位 {slot} 网络重试耗尽后仍失败，任务中止：{result.get('error', '')}")

    report = {
        "status": "completed" if all(item.get("ok") for item in results) else ("prepared" if skip_images else "partial"),
        "input_image": str(input_image.resolve()),
        "input_snapshot": str(input_snapshot.resolve()),
        "source": source,
        "product_source": source_kind.value,
        "product_description": description,
        "top1_asin": str(raw_top.get("id") or raw_top.get("asin") or ""),
        "top1_selection_mode": raw_top.get("_top1_selection_mode", "public_rank_fallback"),
        "top1_reference_review": raw_top.get("_reference_review"),
        "top1_semantic_review": raw_top.get("_reference_semantic_review"),
        "selected_references": [str(path.resolve()) for path in selected],
        "selected_reference_sources": selected_sources,
        "images": results,
        "images_ok": sum(bool(item.get("ok")) for item in results),
        "output_dir": str(destination.resolve()),
        "collection_audit_count": len(audits),
        "image_text_language": language.value,
        "product_copy": {
            "title": resolved_title,
            "name": resolved_name,
            "info": resolved_info,
        },
        "oss_uploaded": False,
    }
    save_json(destination / "run_report.json", report)
    print("[5/5] 完成（未上传 OSS）", flush=True)
    print(json.dumps({
        "status": report["status"],
        "source": source,
        "images_ok": report["images_ok"],
        "output_dir": report["output_dir"],
    }, ensure_ascii=False), flush=True)
    return report
