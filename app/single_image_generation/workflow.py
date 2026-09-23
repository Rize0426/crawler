"""编排单图识别、Top1 采集、参考图筛选和四图生成。"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from app.config import configured_es_url, load_dotenv, validate_service_config
from app.domain.contracts import ImageTextLanguage
from app.generation.images import generate_detail_image, image_prompt, load_image_modules
from app.http_client import USER_AGENT
from app.importers.vision import describe_single_product_image, review_product_candidates, select_generation_references
from app.io_utils import save_json
from app.paths import IMAGE_MODULES_CONFIG, ROOT, image_prompt_path
from app.product_sources import (
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
    default_adapters,
    ensure_taobao_search_succeeded,
    source_route_for_language,
)
from app.product_utils import normalize_product
from app.validation import raise_for_startup_errors
from run_pipeline import (
    dedupe_products,
    fetch_es_candidates,
    rank_products,
    run_browser_collection,
    strict_relevance,
)

SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_INPUT_DIR = ROOT / "resources" / "single-image-input"
DEFAULT_OUTPUT_ROOT = ROOT / "output" / "single-image"
MAX_REFERENCE_CANDIDATES = 12
REFERENCE_COUNT = 3
REVIEW_SHORTLIST_COUNT = 24
REVIEW_DETAIL_COUNT = 12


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


def _raw_product(records: list[dict[str, Any]], asin: str) -> dict[str, Any]:
    """按规范化 ASIN 找回 Top1 的原始采集记录。"""

    return next(
        (item for item in records if str(item.get("id") or item.get("asin") or "") == asin),
        {},
    )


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
        for field in ("_retrieval_score", "_reference_review_score", "_reference_review"):
            if field in item and field not in updated:
                updated[field] = item[field]
        merged.append(updated)
    return merged


def _description_queries(
    description: dict[str, Any],
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[str]:
    """合并精确与参考型检索词，保留所有高价值同义查询。"""
    route = source_route_for_language(language)
    suffix = "zh" if route.language == ImageTextLanguage.ZH_CN else "en"
    queries: list[str] = [str(description.get(route.search_keyword_field) or "").strip()]
    for key in (route.exact_queries_field, route.reference_queries_field, f"search_queries_{suffix}"):
        values = description.get(key)
        if isinstance(values, list):
            queries.extend(str(value).strip() for value in values)
    normalized: list[str] = []
    for query in queries:
        if not query:
            continue
        normalized.extend([query, query.replace("-", " ")])
    return list(dict.fromkeys(value for value in normalized if value))[:12]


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
    query_score = 0.0
    language = ImageTextLanguage(language)
    route = source_route_for_language(language)
    for query in queries:
        tokens = (
            list(dict.fromkeys(re.findall(r"[\u3400-\u9fff]{2,}", query)))
            if language == ImageTextLanguage.ZH_CN
            else list(dict.fromkeys(re.findall(r"[a-z0-9]+", query.lower().replace("-", " "))))
        )
        if tokens:
            if language == ImageTextLanguage.ZH_CN:
                compact = re.sub(r"\s+", "", searchable)
                coverage = sum(token in compact for token in tokens) / len(tokens)
            else:
                coverage = sum(bool(re.search(rf"\b{re.escape(token)}\b", searchable)) for token in tokens) / len(tokens)
            query_score = max(query_score, coverage)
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
    must_score = sum(term in searchable for term in must_terms) / len(must_terms) if must_terms else 0.0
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
    route = source_route_for_language(language)
    hard_exclusions = description.get(route.hard_exclusions_field)
    hard_exclusions = [str(value) for value in hard_exclusions] if isinstance(hard_exclusions, list) else []
    selected: list[dict[str, Any]] = []
    for item in dedupe_products(records):
        searchable = " ".join([str(item.get("title") or ""), str(item.get("summary") or "")]).lower()
        if any(term.lower() in searchable for term in hard_exclusions if term.strip()):
            continue
        if any(strict_relevance(item, query, language=language) for query in queries) or _broad_relevance(item, queries, hard_exclusions, language):
            candidate = dict(item)
            candidate["_retrieval_score"] = round(_candidate_retrieval_score(item, description, queries, language), 6)
            selected.append(candidate)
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
    approved, audit = review_product_candidates(records, description, config)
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
) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    """按语言选择 Amazon/淘宝数据源，并复用同一套候选过滤和图片排名。"""

    route = source_route_for_language(image_text_language)
    title = str(description[route.title_field]).strip()
    core_phrase = str(description[route.search_keyword_field]).strip()
    llm_queries = _description_queries(description, image_text_language)
    queries = llm_queries[:10]
    audits: list[dict[str, Any]] = []

    indexed: list[dict[str, Any]] = []
    ecom_query_audit: list[dict[str, Any]] = []
    if route.source == ProductSourceKind.AMAZON and es_url:
        for query in llm_queries:
            found = fetch_es_candidates(es_url, query)
            indexed.extend(found)
            ecom_query_audit.append({"query": query, "count": len(found)})
    indexed = dedupe_products(indexed)
    save_json(output_dir / "ecom_query_audit.json", ecom_query_audit)
    preliminary = _candidate_shortlist(indexed, description, llm_queries, language=image_text_language)
    save_json(output_dir / "ecom_shortlist.json", preliminary)
    records = _review_candidates(preliminary, description, output_dir, config, "ecom")
    source = "ecom_amazon" if route.source == ProductSourceKind.AMAZON else "taobao"
    save_json(output_dir / "ecom_candidates.json", indexed)
    save_json(output_dir / "ecom_approved.json", records)

    if not records and route.source == ProductSourceKind.AMAZON:
        source = "local_browser"
        records, audit = run_browser_collection(output_dir, queries, details=0, pages=2, headed=headed)
        audits.append(audit)
        records = dedupe_products(records)
        preliminary = _candidate_shortlist(records, description, llm_queries, language=image_text_language)
        save_json(output_dir / "browser_shortlist.json", preliminary)
        if config is not None and preliminary:
            detail_input = output_dir / "browser_review_detail_input.json"
            detail_candidates = preliminary[:REVIEW_DETAIL_COUNT]
            save_json(detail_input, detail_candidates)
            enriched, detail_audit = run_browser_collection(
                output_dir, queries, products_in=detail_input,
                details=len(detail_candidates), pages=1, headed=headed,
            )
            audits.append(detail_audit)
            if enriched:
                preliminary = dedupe_products([*enriched, *preliminary])[:REVIEW_SHORTLIST_COUNT]
        records = _review_candidates(preliminary, description, output_dir, config, "browser")
    elif not records and route.source == ProductSourceKind.TAOBAO:
        adapter = default_adapters()[route.source]
        search_result = adapter.collect_candidates(ProductSearchRequest(
            queries=tuple(queries), output_dir=output_dir, pages=2, headed=headed,
        ))
        audits.append(search_result.audit)
        # 淘宝门禁和采集异常必须先落盘并中止，不能进入“未找到商品”分支。
        save_json(output_dir / "collection_audits.json", audits)
        ensure_taobao_search_succeeded(search_result.audit)
        records = dedupe_products(search_result.records)
        preliminary = _candidate_shortlist(records, description, llm_queries, language=image_text_language)
        save_json(output_dir / "taobao_candidates.json", records)
        save_json(output_dir / "taobao_shortlist.json", preliminary)
        if preliminary:
            detail_candidates = preliminary[:REVIEW_DETAIL_COUNT]
            detail_result = adapter.enrich_details(ProductDetailRequest(
                records=tuple(detail_candidates), output_dir=output_dir,
                limit=len(detail_candidates), headed=headed,
            ))
            audits.append(detail_result.audit)
            if detail_result.records:
                preliminary = dedupe_products([*detail_result.records, *preliminary])[:REVIEW_SHORTLIST_COUNT]
        records = _review_candidates(preliminary, description, output_dir, config, "taobao")
    if not records:
        # 采集器已经返回脱敏审计；即使没有候选，也要先落盘浏览器启动、验证码或超时原因。
        save_json(output_dir / "collection_audits.json", audits)
        source_name = _source_display_name(route.source)
        raise RuntimeError(f"{source_name}未找到经文本及候选复核的同类商品：{core_phrase}")

    if any(item.get("_reference_review_score") is not None for item in records):
        records.sort(key=lambda item: float(item.get("_reference_review_score") or 0), reverse=True)
        raw_top = records[0]
        top = normalize_product(raw_top)
    else:
        products = [normalize_product(item) for item in records]
        ranked = rank_products(
            products, title, core_phrase, [input_image], use_visuals=True,
            language=image_text_language,
        )
        top = ranked[0]
        raw_top = _raw_product(records, top.asin)
    if not raw_top:
        raise RuntimeError(f"无法找回 Top1 原始记录：{top.asin}")

    # 搜索卡片通常只有一张缩略图；当候选素材不足时，批量补抓排名靠前的
    # 候选，而不是只补抓 Top1。这样 Top1 遇验证码时仍可切换到下一名商品。
    detail_candidates = [
        item for item in records[:REVIEW_DETAIL_COUNT]
        if len(normalize_product(item).image_urls) < REFERENCE_COUNT
        or (config is not None and item.get("detail_status") != "success")
    ]
    if detail_candidates:
        detail_input = output_dir / "reference_detail_input.json"
        save_json(detail_input, detail_candidates)
        # 保留旧审计文件名，便于既有运行目录和排障脚本继续读取首选候选。
        save_json(output_dir / "top1_detail_input.json", [detail_candidates[0]])
        if route.source == ProductSourceKind.AMAZON:
            enriched, audit = run_browser_collection(
                output_dir, queries, products_in=detail_input,
                details=len(detail_candidates), pages=1, headed=headed,
            )
        else:
            adapter = default_adapters()[route.source]
            detail_result = adapter.enrich_details(ProductDetailRequest(
                records=tuple(detail_candidates), output_dir=output_dir,
                limit=len(detail_candidates), headed=headed,
            ))
            enriched, audit = detail_result.records, detail_result.audit
        audits.append(audit)
        if enriched:
            records = _merge_enriched_candidates(records, enriched)
            if any(item.get("_reference_review_score") is not None for item in records):
                records.sort(key=lambda item: float(item.get("_reference_review_score") or 0), reverse=True)
            else:
                records.sort(key=lambda item: float(item.get("_retrieval_score") or 0), reverse=True)

    # 先选择已补全且原始图片集达到最低数量的候选；下载阶段还会继续按实际
    # 尺寸、HTTP 和视觉去重结果轮换，不能只相信 URL 数量。
    raw_top = next(
        (item for item in records if len(normalize_product(item).image_urls) >= REFERENCE_COUNT),
        records[0],
    )
    top = normalize_product(raw_top)
    if _candidate_key(raw_top) != _candidate_key(records[0]):
        raw_top["_reference_fallback_reason"] = "首选商品详情图不足，改用下一名素材完整的近似商品"
    # 将已按排名补抓过的候选交给下载阶段；下载器会用实际 accepted 数继续轮换。
    raw_top["_reference_candidate_pool"] = [dict(item) for item in records]

    save_json(output_dir / "top1.json", {
        **asdict(top), "source": source,
        "selection_mode": "llm_reference_value" if raw_top.get("_reference_review_score") is not None else "local_ranking",
        "reference_review_score": raw_top.get("_reference_review_score"),
        "reference_review": raw_top.get("_reference_review"),
        "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
    })
    save_json(output_dir / "collection_audits.json", audits)
    return raw_top, source, audits


def download_reference_candidates(
    raw_top: dict[str, Any],
    destination: Path,
    *,
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
) -> list[Path]:
    """逐候选下载详情图，以实际可用数量决定是否切换商品。"""

    source_kind = ProductSourceKind(source)
    pool = raw_top.get("_reference_candidate_pool")
    candidates = [raw_top]
    if isinstance(pool, list):
        # raw_top 可能是补抓后挑出的第二名，必须优先尝试它，再按原排名补位。
        candidates.extend(item for item in pool if isinstance(item, dict))
    unique_candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for candidate in candidates:
        key = _candidate_key(candidate) or f"anonymous-{len(unique_candidates)}"
        if key not in seen_keys:
            seen_keys.add(key)
            unique_candidates.append(candidate)

    all_audits: list[dict[str, Any]] = []
    for candidate_index, candidate in enumerate(unique_candidates, 1):
        candidate_destination = destination if candidate_index == 1 else destination / f"candidate_{candidate_index:02d}"
        audit = _download_single_reference_candidate(candidate, candidate_destination, source_kind)
        audit["candidate_index"] = candidate_index
        audit["candidate_id"] = _candidate_key(candidate)
        all_audits.append(audit)
        if len(audit["downloaded"]) >= REFERENCE_COUNT:
            if candidate_index > 1:
                # 只有最终下载验证通过的候选才是实际 Top1；更新调用方持有的
                # 原始字典，避免 top1.json、任务快照仍指向失败商品。
                candidate_pool = raw_top.get("_reference_candidate_pool")
                raw_top.clear()
                raw_top.update(candidate)
                if isinstance(candidate_pool, list):
                    raw_top["_reference_candidate_pool"] = candidate_pool
                raw_top["_reference_fallback_reason"] = "前序候选可用参考图不足，按实际下载结果切换候选"
            save_json(destination.parent / "reference_downloads.json", {
                "attempted_candidates": all_audits,
                **audit,
            })
            return [Path(path) for path in audit["downloaded"]]

    last = all_audits[-1] if all_audits else {"candidate_url_count": 0, "downloaded": [], "failures": []}
    save_json(destination.parent / "reference_downloads.json", {
        "attempted_candidates": all_audits,
        "candidate_url_count": last.get("candidate_url_count", 0),
        "downloaded": last.get("downloaded", []),
        "accepted": last.get("accepted", []),
        "failures": last.get("failures", []),
    })
    total = len(last.get("downloaded", []))
    raise RuntimeError(f"候选商品均无法提供 {REFERENCE_COUNT} 张可用详情图，最后候选成功下载 {total} 张")


def _download_single_reference_candidate(
    raw_top: dict[str, Any], destination: Path, source_kind: ProductSourceKind,
) -> dict[str, Any]:
    """下载一个候选商品并返回可审计的尺寸、去重和网络失败明细。"""

    product = normalize_product(raw_top)
    adapter = default_adapters()[source_kind]
    urls = list(dict.fromkeys(adapter.normalize_image_url(url) for url in product.image_urls))
    destination.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    signatures: list[int] = []
    failures: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    for index, url in enumerate(urls, 1):
        if len(downloaded) >= MAX_REFERENCE_CANDIDATES:
            break
        target = destination / f"candidate_{index:02d}.jpg"
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
            with urlopen(request, timeout=30) as response:
                payload = response.read()
            with Image.open(BytesIO(payload)) as source:
                image = source.convert("RGB")
                width, height = image.size
                if min(width, height) < 280:
                    raise ValueError(f"图片尺寸过小：{width}x{height}")
                signature = _average_hash(image)
                if any((signature ^ previous).bit_count() <= 4 for previous in signatures):
                    failures.append({"url": url, "error": "视觉重复图片", "width": width, "height": height})
                    continue
                image.save(target, format="JPEG", quality=94)
            signatures.append(signature)
            downloaded.append(target)
            accepted.append({"url": url, "file": str(target.resolve()), "width": width, "height": height})
        except Exception as error:
            target.unlink(missing_ok=True)
            failures.append({"url": url, "error": str(error)[:300]})
    return {
        "candidate_url_count": len(urls),
        "downloaded": [str(path.resolve()) for path in downloaded],
        "accepted": accepted,
        "failures": failures,
    }


def _amazon_original_image_url(url: str) -> str:
    """移除 Amazon 缩略图尺寸修饰符，优先请求原始分辨率图片。"""
    return re.sub(r"\._[^./]+_\.(?=[A-Za-z0-9]+(?:\?|$))", ".", str(url).strip())


def _average_hash(image: Image.Image) -> int:
    """计算轻量感知哈希，用于识别同图不同尺寸或轻微压缩版本。"""
    gray = ImageOps.fit(image.convert("L"), (8, 8), method=Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())
    average = sum(pixels) / len(pixels)
    value = 0
    for pixel in pixels:
        value = (value << 1) | int(pixel >= average)
    return value


def _select_diverse_reference_indices(paths: list[Path], count: int) -> list[int]:
    """视觉服务不可用时按清晰度和感知差异选择互补参考图。"""
    features: list[tuple[int, int, int]] = []
    for index, path in enumerate(paths, 1):
        with Image.open(path) as image:
            features.append((index, image.width * image.height, _average_hash(image)))
    first = max(features, key=lambda value: value[1])
    selected = [first]
    remaining = [value for value in features if value[0] != first[0]]
    while remaining and len(selected) < count:
        next_item = max(
            remaining,
            key=lambda value: (min((value[2] ^ chosen[2]).bit_count() for chosen in selected), value[1]),
        )
        selected.append(next_item)
        remaining.remove(next_item)
    return [value[0] for value in selected]


def run_single_image_generation(
    input_value: str = "",
    *,
    output_dir: Path | None = None,
    headed: bool = False,
    skip_images: bool = False,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> dict[str, Any]:
    """执行单图入口，并将全部判断依据和本地图片写入独立运行目录。"""

    language = ImageTextLanguage(image_text_language)
    route = source_route_for_language(language)
    started = datetime.now().astimezone()
    destination = output_dir or DEFAULT_OUTPUT_ROOT / f"run-{started:%Y%m%d-%H%M%S}"
    destination.mkdir(parents=True, exist_ok=False)
    config = load_dotenv(ROOT / ".env")
    preflight = validate_service_config(
        config,
        require_text=True,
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
    description = describe_single_product_image(input_image, config, language)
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
    )

    print("[3/5] 下载并识图筛选 3 张生图参考图", flush=True)
    candidates = download_reference_candidates(
        raw_top, destination / "reference_candidates", source=route.source,
    )
    # 下载阶段可能按实际可用图数切换候选，重新落盘最终实际使用的 Top1。
    selected_top = normalize_product(raw_top)
    save_json(destination / "top1.json", {
        **asdict(selected_top), "source": source,
        "selection_mode": "llm_reference_value" if raw_top.get("_reference_review_score") is not None else "local_ranking",
        "reference_review_score": raw_top.get("_reference_review_score"),
        "reference_review": raw_top.get("_reference_review"),
        "reference_fallback_reason": raw_top.get("_reference_fallback_reason"),
    })
    try:
        selection = select_generation_references(candidates, config, count=REFERENCE_COUNT)
        selection["selection_mode"] = "llm_role_coverage"
    except Exception as error:
        selection = {
            "selected_indices": _select_diverse_reference_indices(candidates, REFERENCE_COUNT),
            "selection_mode": "local_visual_diversity_fallback",
            "warnings": [f"参考图 LLM 筛选不可用，已按清晰度和视觉差异降级：{str(error)[:300]}"],
        }
    selected = [candidates[index - 1] for index in selection["selected_indices"]]
    selection["selected_files"] = [str(path.resolve()) for path in selected]
    save_json(destination / "reference_selection.json", selection)

    print("[4/5] 使用现有提示词模板生成四张图片", flush=True)
    prompt_template = image_prompt_path(language).read_text(encoding="utf-8-sig")
    modules = load_image_modules(IMAGE_MODULES_CONFIG)
    prompt_dir = destination / "prompts"
    prompt_dir.mkdir()
    results: list[dict[str, Any]] = []
    references = [input_image, *selected]
    product_copy = str(description[route.product_description_field]).strip()
    for module in modules:
        slot = module["slot"]
        prompt = image_prompt(module["brief"], product_copy, prompt_template, language)
        (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
        result = (
            {"ok": False, "skipped": True, "error": "由 --skip-images 跳过生图请求"}
            if skip_images
            else generate_detail_image(
                config,
                prompt,
                destination / "images" / f"{slot}.jpg",
                references,
            )
        )
        result["slot"] = slot
        results.append(result)
        save_json(destination / f"{slot}.response.json", result)

    report = {
        "status": "completed" if all(item.get("ok") for item in results) else ("prepared" if skip_images else "partial"),
        "input_image": str(input_image.resolve()),
        "input_snapshot": str(input_snapshot.resolve()),
        "source": source,
        "product_description": description,
        "top1_asin": str(raw_top.get("id") or raw_top.get("asin") or ""),
        "top1_selection_mode": "llm_reference_value" if raw_top.get("_reference_review_score") is not None else "local_ranking",
        "top1_reference_review": raw_top.get("_reference_review"),
        "selected_references": [str(path.resolve()) for path in selected],
        "images": results,
        "images_ok": sum(bool(item.get("ok")) for item in results),
        "output_dir": str(destination.resolve()),
        "collection_audit_count": len(audits),
        "image_text_language": language.value,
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
