"""候选商品公开信号、文本和视觉排序。"""

from __future__ import annotations

import math
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PIL import Image

from app.domain.contracts import ImageTextLanguage
from app.models import Product
from app.product_sources.contracts import TOP_PRODUCT_COUNT
from app.product_utils import jaccard_similarity, percentile_ranks
from app.vision.image_features import (
    FEATURE_VERSION,
    ImageFeatures,
    aggregate_pairwise_scores,
    extract_image_features,
    pairwise_similarity,
)

MAX_VISUAL_CANDIDATES = TOP_PRODUCT_COUNT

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

def download_image_features(
    url: str, timeout: int = 15, *, cache_dir: Path | None = None,
) -> ImageFeatures | None:
    """下载候选单张图片并提取可审计的同版本轻量特征。"""

    from io import BytesIO
    from urllib.request import Request, urlopen

    try:
        if cache_dir is not None:
            from app.product_sources.amazon.image_urls import original_image_url
            from app.vision.image_download import cached_image_payload
            from app.vision.reference_download import _download_reference_payload

            if "media-amazon.com/" in url:
                url = original_image_url(url)
            payload, _, _ = cached_image_payload(url, cache_dir, _download_reference_payload)
            with Image.open(BytesIO(payload)) as image:
                return extract_image_features(image)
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
    cache_dir: Path | None = None,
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
        def fetch_feature(item: Product) -> ImageFeatures | None:
            if not item.image_urls:
                return None
            if cache_dir is None:
                return download_image_features(item.image_urls[0])
            return download_image_features(item.image_urls[0], cache_dir=cache_dir)

        from app.vision.image_download import THUMBNAIL_CONCURRENCY

        with ThreadPoolExecutor(max_workers=THUMBNAIL_CONCURRENCY) as executor:
            features_by_candidate = list(executor.map(fetch_feature, candidates))
        for item, downloaded_feature in zip(candidates, features_by_candidate):
            public_score = item.final_score
            pair_audit: list[dict[str, Any]] = []
            candidate_features: list[tuple[str, ImageFeatures]] = []
            image_failures: list[dict[str, str]] = []
            # 搜索阶段每个候选只比较一张卡片首图，避免为了排序扩大下载与请求量。
            for url in item.image_urls[:1]:
                feature = downloaded_feature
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
