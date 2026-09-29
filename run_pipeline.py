"""执行固定且无人工交互的 Amazon 商品研究、内容生成和导出流程。

流程：初始样例 -> Amazon/淘宝检索 -> 浏览器回退 -> Top 10 -> 配置化详情图
-> GPT Listing 优化 -> OSS 上传 -> Excel 导出和审计。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from app.assets.oss import upload_pipeline_assets
from app.config import configured_es_url, load_dotenv, oss_is_configured, validate_service_config
from app.export.excel import load_product_facts, write_import_draft, write_top_csv
from app.generation.images import (
    build_image_payload,
    detail_image_generation_options,
    generate_detail_image,
    image_prompt,
    load_image_modules,
)
from app.generation.text import listing_fallback, optimize_listing
from app.http_client import http_json
from app.io_utils import save_json
from app.models import Product
from app.pipeline.context import PipelineContext, ServiceOptions, default_context
from app.pipeline.stages import validate_input
from app.domain.contracts import ImageTextLanguage
from app.paths import (
    ASSET_GUIDE,
    IMAGE_MODULES_CONFIG,
    IMAGE_PROMPT,
    REFERENCE_IMAGES,
    INITIAL_SAMPLE_DIR,
    ROOT,
    SEED_IMAGE,
    SEED_TXT,
)
from app.product_sources import (
    BROWSER_SEARCH_PAGES_PER_QUERY,
    BROWSER_SEARCH_QUERY_LIMIT,
    MAX_DETAIL_ENRICHMENT_COUNT,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
    TOP_PRODUCT_COUNT,
    default_adapters,
    source_route_for_language,
)
from app.product_utils import (
    jaccard_similarity,
    normalize_product,
    percentile_ranks,
)
from app.seed import extract_seed_content
from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible, query_tokens
from app.vision.image_features import (
    FEATURE_VERSION,
    ImageFeatures,
    aggregate_pairwise_scores,
    compare_image_sets,
    extract_image_features,
    pairwise_similarity,
)
from app.validation import raise_for_startup_errors
from app.vision.contracts import ExternalReferenceUnavailable


MIN_TOP_COUNT = TOP_PRODUCT_COUNT
MAX_VISUAL_CANDIDATES = TOP_PRODUCT_COUNT
MAX_REFERENCE_CANDIDATES = 12
DETAIL_CANDIDATES = MAX_DETAIL_ENRICHMENT_COUNT
PHRASE_STOPWORDS = {
    "a", "an", "and", "for", "of", "the", "with", "new", "colorful",
    "printed", "printable", "custom", "handmade",
}
DIGITAL_MARKERS = {
    "digital download", "digital file", "instant download", "stl file", "stl files",
    "3d model file", "printable file", "svg file", "pdf download",
}


def extract_core_phrase(
    title: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> str:
    """从标题第一个分句中保守提取商品品类核心短语。"""

    language = ImageTextLanguage(language)
    clause = re.split(r"[,|;：\-]", title, maxsplit=1)[0]
    if language == ImageTextLanguage.ZH_CN:
        cjk = re.findall(r"[\u3400-\u9fff]{2,}", clause)
        if cjk:
            return " ".join(cjk[:3])
        latin = re.findall(r"[A-Za-z0-9]+", clause)
        if latin:
            return " ".join(latin[:4]).lower()
        raise ValueError("Cannot derive a Chinese product phrase from the configured title")
    tokens = [
        token.lower()
        for token in re.findall(r"[A-Za-z0-9]+", clause)
        if token.lower() not in PHRASE_STOPWORDS
    ]
    if len(tokens) >= 3:
        # Amazon titles commonly start with a brand or collection name.
        tokens = tokens[-2:]
    if not tokens:
        raise ValueError("Cannot derive an English product phrase from Suggested Title")
    return " ".join(tokens)


def build_search_queries(
    core_phrase: str,
    seed_title: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[str]:
    """根据核心短语和标题动态生成浏览器检索词，不写死商品类型。"""

    language = ImageTextLanguage(language)
    if language == ImageTextLanguage.ZH_CN:
        clauses = [part.strip() for part in re.split(r"[,，|;；：:]", seed_title) if part.strip()]
        queries = [core_phrase, *clauses[:2]]
        return list(dict.fromkeys(query for query in queries if query))[:4]
    queries = [core_phrase]
    core_tokens = set(re.findall(r"[a-z0-9]+", core_phrase.lower()))
    for clause in re.split(r"[,|;:]", seed_title)[1:]:
        qualifiers = [
            token.lower()
            for token in re.findall(r"[A-Za-z0-9]+", clause)
            if token.lower() not in PHRASE_STOPWORDS and token.lower() not in core_tokens
        ]
        if qualifiers:
            queries.append(f"{core_phrase} {' '.join(qualifiers[:3])}")
    return list(dict.fromkeys(query for query in queries if "best seller" not in query.lower()))[:4]


def is_digital_product(text: str) -> bool:
    """判断文本是否表示数字下载、模型文件等非实体商品。"""

    lowered = text.lower()
    return any(marker in lowered for marker in DIGITAL_MARKERS)


def strict_relevance(
    raw: dict[str, Any],
    core_phrase: str,
    *,
    seed_is_digital: bool = False,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> bool:
    """要求包含全部品类词元，并排除与实体样例不符的数字商品。"""

    language = ImageTextLanguage(language)
    searchable = " ".join(
        [
            str(raw.get("title") or ""),
            str(raw.get("summary") or ""),
            " ".join(str(value) for value in raw.get("categories", []) if value),
        ]
    ).lower().replace("-", " ")
    if language == ImageTextLanguage.ZH_CN:
        normalized_searchable = re.sub(r"\s+", "", searchable)
        required_cjk = query_tokens(core_phrase, language)
        if required_cjk and not all(token in normalized_searchable for token in required_cjk):
            return False
        return seed_is_digital or not is_digital_product(searchable)
    # 连字符在 Amazon 标题中可能写作 sci-fi、sci fi 或 scifi，统一后再比较。
    required = re.findall(r"[a-z0-9]+", core_phrase.lower().replace("-", " "))
    if not required or not all(re.search(rf"\b{re.escape(token)}\b", searchable) for token in required):
        return False
    return seed_is_digital or not is_digital_product(searchable)


def build_es_query(core_phrase: str, size: int = 250) -> dict[str, Any]:
    """构建针对标题、摘要、类目和商品信息的 Elasticsearch 查询。"""

    return {
        "size": size,
        "query": {
            "multi_match": {
                "query": core_phrase,
                "fields": ["title^5", "summary^2", "categories", "product_information"],
                "operator": "and",
            }
        },
    }


def fetch_es_candidates(es_url: str, core_phrase: str) -> list[dict[str, Any]]:
    """从内网 Elasticsearch 获取候选，连接失败时返回空列表触发回退。"""

    try:
        response = http_json(
            f"{es_url.rstrip('/')}/_search",
            payload=build_es_query(core_phrase),
            timeout=3,
            retries=0,
        )
        return [hit.get("_source", {}) for hit in response.get("hits", {}).get("hits", [])]
    except Exception as error:
        print(f"[*] 内网 ES ({es_url}) 无法连通或超时: {error}，自动切换至本机爬虫数据源")
        return []


def canonical_key(raw: dict[str, Any]) -> str:
    """优先使用 parent ASIN 构建商品去重键。"""

    return str(raw.get("parent_asin") or raw.get("id") or raw.get("asin") or "").upper()


def record_completeness(raw: dict[str, Any]) -> int:
    """统计候选记录中已填充的关键字段数量。"""

    fields = (
        "title", "url", "summary", "bullet_points", "description", "aplus_text",
        "pricing", "rating", "commentCount", "bsr", "categories", "designExtension",
    )
    return sum(bool(raw.get(field)) for field in fields)


def dedupe_products(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 parent ASIN 去重，并保留字段最完整的变体记录。"""

    selected: dict[str, dict[str, Any]] = {}
    anonymous = 0
    for item in records:
        key = canonical_key(item)
        if not key:
            anonymous += 1
            key = f"ANONYMOUS-{anonymous}"
        current = selected.get(key)
        if current is None or record_completeness(item) > record_completeness(current):
            selected[key] = item
    return list(selected.values())


class DetailNavigationBudget:
    """在单次任务内限制详情页导航，并阻止同一候选被立即重复派发。"""

    def __init__(self, limit: int = MAX_DETAIL_ENRICHMENT_COUNT) -> None:
        self.limit = max(0, min(int(limit), MAX_DETAIL_ENRICHMENT_COUNT))
        self.requested_count = 0
        self.planned_count = 0
        self.attempted_count = 0
        self.succeeded_count = 0
        self.attempted_ids: set[str] = set()
        self.dispatched_ids: set[str] = set()
        self._charged_count = 0

    @property
    def remaining(self) -> int:
        """返回仍可安全派发的详情导航数量。"""

        return max(self.limit - self._charged_count, 0)

    def plan(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按输入顺序选择未派发、未尝试且仍在预算内的候选。"""

        self.requested_count += len(records)
        available = self.remaining
        if available <= 0:
            return []
        planned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for record in records:
            identifier = canonical_key(record)
            status = str(record.get("detail_status") or "not_attempted")
            if (
                not identifier
                or identifier in seen
                or identifier in self.dispatched_ids
                or status != "not_attempted"
            ):
                continue
            seen.add(identifier)
            planned.append(record)
            if len(planned) >= available:
                break

        identifiers = {canonical_key(record) for record in planned}
        self.dispatched_ids.update(identifier for identifier in identifiers if identifier)
        self.planned_count += len(planned)
        # 派发时先占用预算；只有审计明确确认未导航的数量才会归还。
        self._charged_count += len(planned)
        return planned

    def finish(self, planned: list[dict[str, Any]], audit: dict[str, Any]) -> None:
        """按采集器审计登记本轮真实尝试/成功数，并释放未使用预算。"""

        attempted = self._audit_count(audit, "detail_attempted")
        succeeded = self._audit_count(audit, "detail_succeeded")
        attempted = min(attempted, len(planned), self.limit - self.attempted_count)
        succeeded = min(succeeded, attempted)
        self.attempted_count += attempted
        self.succeeded_count += succeeded
        self._charged_count -= len(planned) - attempted

        audit_ids = [
            canonical_key({"id": item.get("id") or item.get("asin")})
            for item in audit.get("detail_audits", [])
            if isinstance(item, dict) and (item.get("id") or item.get("asin"))
        ]
        if len(audit_ids) < attempted:
            audit_ids.extend(
                canonical_key(record)
                for record in planned
                if record.get("url") and canonical_key(record) not in audit_ids
            )
        self.attempted_ids.update(identifier for identifier in audit_ids[:attempted] if identifier)

    def audit(self) -> dict[str, Any]:
        """输出任务级汇总；requested/planned/attempted/succeeded 保持各自语义。"""

        return {
            "detail_limit": self.limit,
            "detail_requested": self.requested_count,
            "detail_requested_count": self.requested_count,
            "detail_planned": self.planned_count,
            "detail_planned_count": self.planned_count,
            "detail_attempted": self.attempted_count,
            "detail_attempted_count": self.attempted_count,
            "detail_succeeded": self.succeeded_count,
            "detail_succeeded_count": self.succeeded_count,
            "detail_skipped_count": self.planned_count - self.attempted_count,
            "detail_remaining_budget": self.remaining,
            "attempted_ids": sorted(self.attempted_ids),
            "dispatched_ids": sorted(self.dispatched_ids),
        }

    @staticmethod
    def _audit_count(audit: dict[str, Any], field: str) -> int:
        value = audit.get(field, audit.get(f"{field}_count", 0))
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0


def needs_browser_fallback(relevant_count: int, minimum: int = MIN_TOP_COUNT) -> bool:
    """判断严格相关候选数量是否不足，需要浏览器数据源补充。"""

    return relevant_count < minimum


def robust_image_feature(image: Image.Image) -> list[float]:
    """兼容旧调用方的统一特征包装，底层统一使用版本化特征。"""
    features = extract_image_features(image)
    hash_bits = [float((features.difference_hash >> bit) & 1) for bit in range(64)]
    return hash_bits + list(features.color_histogram) + list(features.luminance_layout)


def mean_seed_vector(paths: list[Path]) -> list[float]:
    """对全部初始样例图片特征求平均，形成样例代表向量。"""

    vectors = [robust_image_feature(Image.open(path)) for path in paths]
    if not vectors:
        raise ValueError("No initial sample image is available")
    return [sum(values) / len(vectors) for values in zip(*vectors)]


def download_robust_vector(url: str, timeout: int = 15) -> list[float] | None:
    """下载公开商品主图并提取轻量特征，失败时返回空值。"""

    from io import BytesIO
    from urllib.request import Request, urlopen
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        with urlopen(req, timeout=timeout) as resp:
            return robust_image_feature(Image.open(BytesIO(resp.read())))
    except Exception:
        return None


def download_image_features(url: str, timeout: int = 15) -> ImageFeatures | None:
    """下载候选单张图片并提取可审计的同版本轻量特征。"""

    from io import BytesIO
    from urllib.request import Request, urlopen

    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
        with urlopen(req, timeout=timeout) as response:
            with Image.open(BytesIO(response.read())) as image:
                return extract_image_features(image)
    except Exception:
        return None


def parse_bsr_rank(value: str) -> int:
    """从 Amazon BSR 文本中提取第一个整数排名。"""

    match = re.search(r"#\s*([0-9,]+)", value or "")
    return int(match.group(1).replace(",", "")) if match else 0


def rank_products(
    products: list[Product],
    seed_title: str,
    core_phrase: str,
    seed_images: list[Path],
    *,
    use_visuals: bool,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[Product]:
    """结合公开详情指标、文本相关性和图片相似度计算本次综合排名。"""

    bought = percentile_ranks([float(item.bought_count) for item in products])
    reviews = percentile_ranks([math.log1p(max(item.review_count, 0)) for item in products])
    ratings = percentile_ranks([item.rating for item in products])
    bsr_values = [parse_bsr_rank(item.bsr) for item in products]
    # BSR 越小排位越高，倒数分位数代表质量
    bsr_quality = percentile_ranks([1 / value if value else 0 for value in bsr_values])
    language = ImageTextLanguage(language)
    core_tokens = set(re.findall(r"[a-z0-9]+", core_phrase.lower().replace("-", " ")))
    core_cjk = [token for token in re.findall(r"[\u3400-\u9fff]{2,}", core_phrase) if token]

    for index, item in enumerate(products):
        corpus = " ".join([item.title, *item.categories, item.bullet_text])
        item.text_similarity = jaccard_similarity(seed_title, corpus)
        normalized_corpus = corpus.lower().replace("-", " ")
        if language == ImageTextLanguage.ZH_CN and core_cjk:
            exact_type = all(token in re.sub(r"\s+", "", normalized_corpus) for token in core_cjk)
        else:
            exact_type = all(re.search(rf"\b{re.escape(token)}\b", normalized_corpus) for token in core_tokens)
        relevance = 1.0 if exact_type else 0.1
        # 客观市场热度加权：月购 (35%) + 评论量对数 (25%) + BSR质量 (25%) + 评分 (15%)
        item.hot_score = (
            0.35 * bought[index]
            + 0.25 * reviews[index]
            + 0.25 * bsr_quality[index]
            + 0.15 * ratings[index]
        )
        # 先用文字/品类门槛隔离异类，再平衡品类、素材丰富度、热度与标题相似度。
        image_richness = min(len(item.image_urls), 3) / 3
        local_score = (
            0.35 * relevance + 0.20 * image_richness
            + 0.15 * item.hot_score + 0.10 * item.text_similarity
        ) / 0.80
        item.final_score = local_score
        item._public_rank_score = local_score

    public_ranked = sorted(products, key=lambda item: item.final_score, reverse=True)
    if use_visuals and public_ranked:
        seed_features: list[ImageFeatures] = []
        seed_failures: list[dict[str, str]] = []
        for path in seed_images:
            try:
                with Image.open(path) as image:
                    seed_features.append(extract_image_features(image))
            except Exception as error:
                seed_failures.append({"path": str(path), "reason": str(error)[:300]})
        # 先由热度与文本相关性锁定 Top10，视觉只负责在该集合内选择更合适的参考商品。
        candidates = public_ranked[:MAX_VISUAL_CANDIDATES]
        for item in candidates:
            public_score = item.final_score
            pair_audit: list[dict[str, Any]] = []
            candidate_features: list[tuple[str, ImageFeatures]] = []
            image_failures: list[dict[str, str]] = []
            # 搜索阶段每个候选只比较一张卡片首图，避免为了排序扩大下载与请求量。
            for url in item.image_urls[:1]:
                feature = download_image_features(url)
                if feature is None:
                    image_failures.append({"url": url, "reason": "download_or_feature_failed"})
                else:
                    candidate_features.append((url, feature))
            if seed_features and candidate_features:
                scores: list[float] = []
                for seed_index, seed_feature in enumerate(seed_features, 1):
                    for url, candidate_feature in candidate_features:
                        score = pairwise_similarity(seed_feature, candidate_feature)
                        scores.append(score)
                        pair_audit.append({
                            "seed_index": seed_index, "candidate_url": url,
                            "score": round(score, 6), "feature_version": FEATURE_VERSION,
                        })
                aggregate = aggregate_pairwise_scores(scores, top_k=3)
                item.image_similarity = float(aggregate["score"])
                item.image_similarity_max = float(aggregate["max_score"])
                item.image_similarity_top_k_mean = float(aggregate["top_k_mean"])
                item.image_similarity_pair_count = int(aggregate["pair_count"])
                item.image_similarity_feature_version = FEATURE_VERSION
                # 未成功提取视觉分数时不补 0，避免把数据失败伪装成不相似。
                # Top10 内选择参考商品时以视觉相似度为主，公开热度/相关性为辅。
                item.final_score = 0.40 * public_score + 0.60 * item.image_similarity
            item.image_similarity_audit = {
                "feature_version": FEATURE_VERSION,
                "aggregation": "max_plus_top3_mean",
                "max_score": item.image_similarity_max,
                "top_k_mean": item.image_similarity_top_k_mean,
                "score": item.image_similarity,
                "pair_count": item.image_similarity_pair_count,
                "candidate_image_count": len(candidate_features),
                "candidate_image_failure_count": len(image_failures),
                "seed_image_count": len(seed_features),
                "seed_image_failures": seed_failures,
                "image_failures": image_failures,
                "pairs": pair_audit,
            }

        visual_ranked = sorted(candidates, key=lambda item: item.final_score, reverse=True)
        public_ranked = [*visual_ranked, *public_ranked[len(candidates):]]

    for item in public_ranked:
        item.confidence = "high: verified public signals (sales/reviews/rating/relevance/visual)"
    return public_ranked


def run_browser_collection(
    output_dir: Path,
    queries: list[str],
    *,
    products_in: Path | None = None,
    details: int = 0,
    pages: int = 1,
    headed: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """以子进程运行本机浏览器采集器，并读取商品和审计结果。"""

    queries = list(dict.fromkeys(query.strip() for query in queries if query.strip()))[:BROWSER_SEARCH_QUERY_LIMIT]
    pages = min(max(pages, 1), BROWSER_SEARCH_PAGES_PER_QUERY)
    details = min(max(details, 0), MAX_DETAIL_ENRICHMENT_COUNT)
    suffix = "details" if products_in else "search"
    products_path = output_dir / f"browser_{suffix}_products.json"
    issues_path = output_dir / f"browser_{suffix}_audit.json"
    command = [
        sys.executable,
        str(ROOT / "amazon_browser_collect.py"),
        "--out", str(products_path),
        "--issues", str(issues_path),
        "--pages", str(pages),
        "--details", str(details),
    ]
    for query in queries:
        command.extend(["--query", query])
    if products_in:
        command.extend(["--products-in", str(products_in)])
    if headed:
        command.append("--headed")
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=1200)
    audit: dict[str, Any] = {
        "returncode": completed.returncode,
        "stdout": completed.stdout[-3000:],
        "stderr": completed.stderr[-3000:],
    }
    if issues_path.exists():
        audit.update(json.loads(issues_path.read_text(encoding="utf-8-sig")))
    records = json.loads(products_path.read_text(encoding="utf-8-sig")) if products_path.exists() else []
    return records, audit


def enrich_top1_details(
    candidate: dict[str, Any],
    *,
    source: ProductSourceKind | str,
    output_dir: Path,
    queries: list[str] | None = None,
    headed: bool = False,
    adapter: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any], str | None]:
    """只补全最终 Top1，并返回源审计、任务预算审计与可报告错误。"""

    source = ProductSourceKind(source)
    budget = DetailNavigationBudget(limit=1)
    planned = budget.plan([candidate])
    if not planned:
        return dict(candidate), None, budget.audit(), None

    try:
        if source == ProductSourceKind.AMAZON:
            detail_input = output_dir / "top1_detail_input.json"
            save_json(detail_input, planned)
            enriched, detail_audit = run_browser_collection(
                output_dir, queries or [], products_in=detail_input,
                details=1, pages=1, headed=headed,
            )
        else:
            adapter = adapter or default_adapters()[source]
            result = adapter.enrich_details(ProductDetailRequest(
                records=tuple(planned), output_dir=output_dir, limit=1, headed=headed,
            ))
            enriched, detail_audit = result.records, result.audit
        budget.finish(planned, detail_audit)
    except Exception as error:
        # 派发后发生的不确定失败保留预算占用，本任务不再启动第二次浏览器重试。
        return dict(candidate), None, budget.audit(), f"{type(error).__name__}: {str(error)[:1100]}"

    selected_key = canonical_key(candidate)
    enriched_top = next(
        (item for item in enriched if canonical_key(item) == selected_key),
        enriched[0] if enriched else candidate,
    )
    return dict(enriched_top), detail_audit, budget.audit(), None


def write_markdown_report(path: Path, report: dict[str, Any]) -> None:
    """把结构化运行报告转换为便于阅读的 Markdown 问题报告。"""

    issues = report.get("issues", [])
    lines = [
        "# 完整自动化流程运行报告",
        "",
        f"- 状态：`{report['status']}`",
        f"- 初始标题：{report['seed']['title']}",
        f"- 核心检索词：`{report['seed']['core_phrase']}`",
        f"- 内网严格相关候选：{report['sources']['es_relevant_count']}",
        f"- 是否触发浏览器回退：{report['sources']['browser_fallback_used']}",
        f"- 最终 Top 数量：{report['ranking']['top_count']}",
        f"- Top 详情抓取成功：{report['ranking']['detail_success_count']}",
        f"- 生图成功：{sum(bool(item.get('ok')) for item in report['images'])}/{len(report['images'])}",
        f"- GPT Listing：{report['listing'].get('ok', False)}",
        f"- 本地导出可用：{report['local_export_ready']}",
        f"- 平台直接导入可用：{report['platform_import_ready']}",
        "",
        "## 已知边界",
        "",
        "- Top 10 是基于当前公开信号（月购、评论、评分、BSR、文本与本地图片相似度）的当前排名，不是历史销量绝对榜单。",
        "- Amazon 页面未公开的字段保持为空；CAPTCHA/robot 页面只记录，不绕过。",
        f"- OSS 上传完成：{report.get('oss', {}).get('upload_complete', False)}；公网 HTTPS 访问完成：{report.get('oss', {}).get('public_access_complete', False)}。",
        "- 缺少真实 SKU、规格、价格、库存、品牌 ID 或类目 ID 时只能生成草稿，不能直接导入平台。",
        "- 文案生成受已确认商品事实、Amazon 合规要求、模型上下文/输出上限和供应商限流约束；不允许模型补造事实。",
        "",
        "## 问题",
        "",
    ]
    if issues:
        lines.extend(f"- `{item.get('stage', 'unknown')}`：{item.get('error') or item.get('issue')}" for item in issues)
    else:
        lines.append("- 未记录运行问题。")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(args: argparse.Namespace, context: PipelineContext | None = None) -> int:
    """执行一次无交互流程，并保存全部中间结果和审计产物。"""

    started = datetime.now().astimezone()
    language = ImageTextLanguage(
        getattr(context, "image_text_language", None)
        or getattr(args, "image_text_language", ImageTextLanguage.EN)
    )
    pipeline_context = context or default_context(
        ROOT / "output" / f"run-{started:%Y%m%d-%H%M%S}",
        image_text_language=language,
    )
    language = pipeline_context.image_text_language
    route = source_route_for_language(language)
    output_dir = pipeline_context.output_dir
    output_dir.mkdir(parents=True, exist_ok=context is not None)
    issues: list[dict[str, Any]] = []
    config = load_dotenv(ROOT / ".env")
    stage_validation = validate_input(pipeline_context)
    preflight = [
        {"level": item.level.value, "area": item.field or "input", "message": item.message}
        for item in stage_validation.issues
    ]
    preflight.extend(validate_service_config(
        config,
        require_text=not args.skip_copy and not args.offline,
        require_image=not args.skip_images and not args.offline,
        require_oss=False,
    ))
    save_json(output_dir / "preflight.json", preflight)
    raise_for_startup_errors(preflight)
    issues.extend(
        {"stage": f"preflight:{item['area']}", "issue": item["message"]}
        for item in preflight
        if item.get("level") == "warning"
    )
    seed = extract_seed_content(
        pipeline_context.seed_listing_path.read_text(encoding="utf-8-sig"), language,
    )
    if not seed.get("title"):
        raise RuntimeError(f"当前语言 {language.value} 缺少商品标题")
    core_phrase = extract_core_phrase(seed["title"], language)
    queries = build_search_queries(core_phrase, seed["title"], language)
    seed_is_digital = is_digital_product(" ".join(seed.values()))
    retrieval_intent = RetrievalIntent.from_listing(
        core_phrase, seed["title"], seed.get("search_terms", ""), language,
    )
    queries = list(dict.fromkeys([*queries, *retrieval_intent.queries()]))[:12]
    browser_queries = queries[:BROWSER_SEARCH_QUERY_LIMIT]
    browser_pages = min(max(args.browser_pages, 1), BROWSER_SEARCH_PAGES_PER_QUERY)
    is_eligible = lambda item: candidate_is_eligible(
        item, retrieval_intent,
        strict_match=lambda candidate, query: strict_relevance(
            candidate, query, seed_is_digital=seed_is_digital, language=language,
        ),
    )
    sample_images = pipeline_context.seed_images
    asset_guide = pipeline_context.asset_guide_path.read_text(encoding="utf-8-sig")
    prompt_template = pipeline_context.image_prompt_path.read_text(encoding="utf-8-sig")
    image_modules = load_image_modules(pipeline_context.image_modules_path)

    print(f"[1/8] {route.source.value} 检索：{core_phrase}", flush=True)
    es_raw: list[dict[str, Any]] = []
    ecom_query_audit: list[dict[str, Any]] = []
    if args.products_json:
        source_path = Path(args.products_json)
        if not source_path.is_absolute():
            source_path = ROOT / source_path
        es_raw = json.loads(source_path.read_text(encoding="utf-8-sig"))
    elif route.source == ProductSourceKind.AMAZON and not args.offline:
        for query in queries:
            started_at = datetime.now().astimezone().isoformat()
            try:
                found = fetch_es_candidates(args.es_url, query)
                es_raw.extend(found)
                ecom_query_audit.append({
                    "source": "amazon_es", "query": query, "started_at": started_at,
                    "finished_at": datetime.now().astimezone().isoformat(), "count": len(found),
                    "status": "success", "error": None,
                })
            except Exception as error:
                ecom_query_audit.append({
                    "source": "amazon_es", "query": query, "started_at": started_at,
                    "finished_at": datetime.now().astimezone().isoformat(), "count": 0,
                    "status": "failed", "error": str(error)[:1200],
                })
        if ecom_query_audit and not any(item["status"] == "success" for item in ecom_query_audit):
            issues.append({"stage": "elasticsearch", "error": "All candidate queries failed"})
    es_relevant = [item for item in es_raw if is_eligible(item)]
    save_json(output_dir / "es_candidates.json", es_raw)
    save_json(output_dir / "es_relevant.json", es_relevant)
    save_json(output_dir / "ecom_query_audit.json", ecom_query_audit)
    save_json(output_dir / "all_candidates.json", es_raw)

    browser_used = needs_browser_fallback(len(dedupe_products(es_relevant)))
    browser_audits: list[dict[str, Any]] = []
    browser_relevant: list[dict[str, Any]] = []
    browser_source_raw: list[dict[str, Any]] = []
    source_adapter = None
    if browser_used and route.source == ProductSourceKind.AMAZON and not args.offline:
        print("[2/8] Amazon 内网不足 10 条，自动启动本机浏览器搜索", flush=True)
        try:
            browser_raw, search_audit = run_browser_collection(
                output_dir, browser_queries, details=0, pages=browser_pages, headed=args.headed
            )
            browser_audits.append(search_audit)
            browser_source_raw.extend(browser_raw)
            browser_relevant = [item for item in browser_raw if is_eligible(item)]
        except Exception as error:
            issues.append({"stage": "browser_fallback", "error": str(error)[:1200]})
    elif route.source == ProductSourceKind.TAOBAO and not args.products_json and not args.offline:
        # 中文批次只通过淘宝 Playwright 采集，随后沿用相同的文本过滤和排序逻辑。
        print("[2/8] 使用淘宝 Playwright 搜索与商详页", flush=True)
        try:
            source_adapter = default_adapters()[route.source]
            search_result = source_adapter.collect_candidates(ProductSearchRequest(
                queries=tuple(browser_queries), output_dir=output_dir,
                pages=browser_pages, headed=args.headed,
            ))
            browser_audits.append(search_result.audit)
            taobao_raw = dedupe_products(search_result.records)
            browser_source_raw.extend(taobao_raw)
            browser_relevant = [item for item in taobao_raw if is_eligible(item)]
        except Exception as error:
            issues.append({"stage": "taobao_playwright", "error": str(error)[:1200]})
    else:
        print("[2/8] 候选足够或离线模式，不启动浏览器", flush=True)

    save_json(output_dir / "browser_audits.json", browser_audits)
    combined_raw = dedupe_products([*es_relevant, *browser_relevant])
    combined_raw = [item for item in combined_raw if is_eligible(item)]
    save_json(output_dir / "relevant_candidates.json", combined_raw)
    combined_keys = {str(item.get("id") or item.get("asin") or "") for item in combined_raw}
    all_raw = dedupe_products([*es_raw, *browser_source_raw])
    save_json(output_dir / "all_candidates.json", all_raw)
    save_json(output_dir / "rejected_candidates.json", [
        item for item in all_raw if str(item.get("id") or item.get("asin") or "") not in combined_keys
    ])

    print("[3/8] 计算当前公开信号 Top 10 与本地图片相似度", flush=True)
    products = [normalize_product(item) for item in combined_raw]
    ranked = rank_products(
        products,
        seed["title"],
        core_phrase,
        sample_images,
        use_visuals=not args.skip_visuals and not args.offline,
        language=language,
    )
    top_products = ranked[:TOP_PRODUCT_COUNT]
    raw_by_key = {str(item.get("id") or item.get("asin") or ""): item for item in combined_raw}
    reference_candidate_pool: list[dict[str, Any]] = []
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
        reference_candidate_pool.append(reference_candidate)
        if len(reference_candidate_pool) >= TOP_PRODUCT_COUNT:
            break

    detail_budget_audit = DetailNavigationBudget(limit=1).audit()
    if reference_candidate_pool and not args.offline:
        selected = reference_candidate_pool[0]
        enriched, detail_audit, detail_budget_audit, detail_error = enrich_top1_details(
            selected,
            source=route.source,
            output_dir=output_dir,
            queries=browser_queries,
            headed=args.headed,
            adapter=source_adapter,
        )
        for field in (
            "_public_rank_score", "_retrieval_score", "final_score",
            "image_similarity", "image_similarity_audit",
        ):
            enriched[field] = selected.get(field)
        reference_candidate_pool[0] = enriched
        selected_key = canonical_key(selected)
        combined_raw = [enriched if canonical_key(item) == selected_key else item for item in combined_raw]
        all_raw = [enriched if canonical_key(item) == selected_key else item for item in all_raw]
        save_json(output_dir / "relevant_candidates.json", combined_raw)
        save_json(output_dir / "all_candidates.json", all_raw)
        if detail_audit is not None:
            browser_audits.append(detail_audit)
        if detail_error:
            issues.append({"stage": "detail_enrichment", "error": detail_error})

    save_json(output_dir / "detail_navigation_audit.json", detail_budget_audit)
    save_json(output_dir / "browser_audits.json", browser_audits)
    # 生图前由共享视觉语义服务在 Top10 中重新确认 Top1，不能只传公开排名首项。
    save_json(output_dir / "reference_candidate_pool.json", reference_candidate_pool[:TOP_PRODUCT_COUNT])
    write_top_csv(top_products, output_dir / "top10_current_public_signals.csv")
    save_json(output_dir / "top10.json", [asdict(item) for item in top_products])
    save_json(output_dir / "visual_similarity_audit.json", {
        "feature_version": next((item.image_similarity_feature_version for item in top_products if item.image_similarity_feature_version), None),
        "seed_images": [str(path.resolve()) for path in sample_images],
        "seed_boundary": "PipelineContext.seed_images only",
        "candidates": [
            {"asin": item.asin, "title": item.title, **(item.image_similarity_audit or {})}
            for item in top_products
        ],
    })
    save_json(output_dir / "retrieval_intent.json", {
        **retrieval_intent.__dict__, "language": retrieval_intent.language.value,
        "queries": retrieval_intent.queries(),
    })

    print("[4/8] 调用 GPT 优化 Listing", flush=True)
    if args.skip_copy or args.offline:
        listing = listing_fallback(seed)
        listing_meta = {"ok": False, "skipped": True, "fallback": True, "error": "Skipped by command option"}
    else:
        listing, listing_meta = optimize_listing(config, seed, asset_guide, top_products)
    save_json(output_dir / "optimized_listing.json", listing)
    save_json(output_dir / "optimized_listing.meta.json", listing_meta)
    if not listing_meta.get("ok") and not listing_meta.get("skipped"):
        issues.append({"stage": "listing", "error": listing_meta.get("error", "unknown text error")})

    print(f"[5/8] 生成 {len(image_modules)} 张同类风格详情图", flush=True)
    prompt_dir = output_dir / "prompts"
    prompt_dir.mkdir()
    image_results: list[dict[str, Any]] = []
    external_reference_paths: list[Path] = []
    if args.skip_images or args.offline:
        reference_paths = pipeline_context.reference_images[:3]
    else:
        # CLI 与 Web worker 共用同一套候选参考图下载、尺寸过滤和视觉去重逻辑。
        from app.vision.reference_service import ensure_generation_references

        reference_paths = ensure_generation_references(
            explicit_paths=pipeline_context.reference_images,
            candidate_file=output_dir / "reference_candidate_pool.json",
            destination=output_dir,
            config=config,
            source=route.source,
            input_images=sample_images,
        )
        selection = json.loads((output_dir / "reference_selection.json").read_text(encoding="utf-8"))
        external_reference_paths = [
            Path(item["file"])
            for item in selection.get("selected_sources", [])
            if isinstance(item, dict) and item.get("candidate_id") and item.get("url")
        ]
        if not external_reference_paths:
            raise ExternalReferenceUnavailable("参考图选择结果中没有有效外部商品图片")
    if not (args.skip_images or args.offline) and not reference_paths:
        raise RuntimeError("没有有效外部商品参考图，禁止发起生图请求")
    api_references = [*pipeline_context.seed_images[:1], *reference_paths]
    product_copy = pipeline_context.seed_listing_path.read_text(encoding="utf-8-sig").strip()
    detail_options = detail_image_generation_options(route.source, language)
    for module in image_modules:
        slot = module["slot"]
        # 生图提示词注入完整商品信息 TXT，避免中文模式退回英文标题或旧文案。
        prompt = image_prompt(
            module["brief"], product_copy, prompt_template, language,
            external_reference_count=len(reference_paths),
        )
        (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
        if args.skip_images or args.offline:
            result = {"ok": False, "skipped": True, "error": "Skipped by command option"}
        else:
            result = generate_detail_image(
                config, prompt, output_dir / "images" / f"{slot}.jpg", api_references,
                external_reference_paths=external_reference_paths,
                **detail_options,
            )
        result["slot"] = slot
        image_results.append(result)
        save_json(output_dir / f"{slot}.response.json", result)
        if not result.get("ok") and not result.get("skipped"):
            issues.append({"stage": f"image:{slot}", "error": result.get("error", "unknown image error")})
            raise RuntimeError(f"图片槽位 {slot} 重试一次后仍失败，流水线中止：{result.get('error', '')}")

    facts = load_product_facts(pipeline_context.product_facts_path)
    print("[6/8] 上传商品图片到阿里云 OSS", flush=True)
    if args.offline or args.skip_oss:
        oss_assets = {
            "configured": oss_is_configured(config),
            "skipped": True,
            "reason": "Skipped by command option",
            "upload_complete": False,
            "public_access_complete": False,
        }
    elif oss_is_configured(config):
        oss_assets = upload_pipeline_assets(
            config,
            pipeline_context.seed_images[0],
            image_results,
            product_id=str(facts.get("spu") or core_phrase),
        )
        for item in oss_assets.get("issues", []):
            issues.append({"stage": f"oss:{item.get('asset', 'unknown')}", "error": item.get("error", "unknown OSS error")})
    else:
        oss_assets = {
            "configured": False,
            "skipped": True,
            "reason": "OSS configuration is not present",
            "upload_complete": False,
            "public_access_complete": False,
        }
    save_json(output_dir / "oss_assets.json", oss_assets)

    print("[7/8] 自动填入现有批量导入模板", flush=True)
    import_path = output_dir / "批量导入结果.xlsx"
    export_audit = write_import_draft(
        import_path,
        listing,
        image_results,
        facts=facts,
        asset_bundle=oss_assets,
    )
    save_json(output_dir / "import_validation.json", export_audit)

    image_complete = len(image_results) == len(image_modules) and all(item.get("ok") for item in image_results)
    detail_success = sum(item.get("detail_status") == "success" for item in combined_raw if canonical_key(item) in {item.parent_asin or item.asin for item in top_products})
    hard_failure = not listing_meta.get("ok") and not listing_meta.get("skipped") and not listing_meta.get("fallback")
    report = {
        "status": "completed_with_failures" if hard_failure else "completed",
        "started_at": started.isoformat(),
        "finished_at": datetime.now().astimezone().isoformat(),
        "seed": {"title": seed["title"], "core_phrase": core_phrase, "search_queries": queries, "sample_image_count": len(sample_images)},
        "sources": {
            "primary": args.es_url,
            "es_returned_count": len(es_raw),
            "es_relevant_count": len(dedupe_products(es_relevant)),
            "browser_fallback_used": browser_used and not args.offline,
            "browser_relevant_count": len(browser_relevant),
            "combined_relevant_count": len(combined_raw),
            "browser_audits": browser_audits,
        },
        "ranking": {
            "label": "current_public_signals_top10",
            "top_count": len(top_products),
            "detail_success_count": detail_success,
            "signals": ["monthly_bought", "reviews", "rating", "bsr", "text_relevance", "local_image_similarity"],
            "historical_sales_claim": False,
        },
        "images": image_results,
        "listing": listing_meta,
        "copy_provider_boundary": "optimize_listing() via POST /chat/completions",
        "image_api_route": "independent service: /images/edits with references, then /images/generations fallback; shared service: /responses",
        "local_export_ready": import_path.exists(),
        "asset_set_complete": image_complete,
        "platform_import_ready": bool(export_audit.get("import_ready")),
        "platform_import_blockers": export_audit.get("blockers", []),
        "oss_used": bool(oss_assets.get("upload_complete")),
        "oss": oss_assets,
        "import": export_audit,
        "preflight": preflight,
        "issues": issues,
        "output_dir": str(output_dir.resolve()),
    }
    save_json(output_dir / "run_report.json", report)
    write_markdown_report(output_dir / "完整自动化流程问题报告.md", report)
    print("[8/8] 完成", flush=True)
    print(json.dumps({
        "status": report["status"],
        "top_count": len(top_products),
        "images_ok": sum(bool(item.get("ok")) for item in image_results),
        "listing_ok": bool(listing_meta.get("ok")),
        "output_dir": str(output_dir.resolve()),
    }, ensure_ascii=False), flush=True)
    return 1 if hard_failure else 0


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数，默认值来自配置而不是本机硬编码。"""

    config = load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--es-url", default=configured_es_url(config))
    parser.add_argument("--products-json", default="", help="Use a local JSON array as the primary source")
    parser.add_argument("--browser-pages", type=int, default=2)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--skip-visuals", action="store_true", help="Skip competitor image downloads for ranking")
    parser.add_argument("--skip-images", action="store_true", help="Write prompts but do not call image generation")
    parser.add_argument("--skip-copy", action="store_true", help="Use seed copy without calling GPT")
    parser.add_argument("--skip-oss", action="store_true", help="Keep generated images local and skip OSS upload")
    parser.add_argument("--offline", action="store_true", help="Disable ES, browser and API calls")
    parser.add_argument(
        "--image-text-language", choices=[item.value for item in ImageTextLanguage],
        default=ImageTextLanguage.EN.value, help="图片内可见文案语言及对应商品数据源",
    )
    return parser


if __name__ == "__main__":
    try:
        raise SystemExit(run(build_parser().parse_args()))
    except Exception as error:
        print(f"FATAL: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
