"""候选商品外部参考图的下载、校验、跨商品聚合与来源审计。"""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from app.http_client import USER_AGENT
from app.io_utils import save_json
from app.product_sources import ProductSourceKind, default_adapters
from app.product_utils import normalize_product
from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible
from app.vision.contracts import ExternalReferenceUnavailable


REFERENCE_COUNT = 3
MAX_REFERENCE_CANDIDATES = 12


def candidate_key(raw: dict[str, Any]) -> str:
    """返回候选的稳定键，避免同一商品因多个查询重复下载。"""

    return str(raw.get("id") or raw.get("asin") or raw.get("url") or "").strip()


def download_reference_candidates(
    raw_top: dict[str, Any],
    destination: Path,
    *,
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    input_images: list[Path] | None = None,
    download_one: Callable[[dict[str, Any], Path, ProductSourceKind], dict[str, Any]] | None = None,
) -> list[Path]:
    """逐候选验证图片，合并最多三张外图并用输入主图相似度确定 Top1。"""

    source_kind = ProductSourceKind(source)
    pool = raw_top.get("_reference_candidate_pool")
    candidates = [raw_top]
    if isinstance(pool, list):
        candidates.extend(item for item in pool if isinstance(item, dict))
    unique_candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    intent_data = raw_top.get("_retrieval_intent")
    intent = RetrievalIntent(**intent_data) if isinstance(intent_data, dict) else None
    for candidate in candidates:
        key = candidate_key(candidate) or f"anonymous-{len(unique_candidates)}"
        if key in seen_keys:
            continue
        if intent is not None and not candidate_is_eligible(candidate, intent):
            continue
        if intent is None:
            searchable = " ".join((
                str(candidate.get("title") or ""), str(candidate.get("summary") or ""),
                " ".join(str(item) for item in candidate.get("categories", []) if item),
            )).lower()
            exclusions = raw_top.get("_hard_exclusions", [])
            if any(str(term).strip().lower() in searchable for term in exclusions if str(term).strip()):
                continue
        seen_keys.add(key)
        unique_candidates.append(candidate)

    downloader = download_one or download_single_reference_candidate
    audits: list[dict[str, Any]] = []
    validated: list[dict[str, Any]] = []
    signatures: list[int] = []
    for candidate_index, candidate in enumerate(unique_candidates, 1):
        candidate_dir = destination if candidate_index == 1 else destination / f"candidate_{candidate_index:02d}"
        audit = downloader(candidate, candidate_dir, source_kind)
        audit["candidate_index"] = candidate_index
        audit["candidate_id"] = candidate_key(candidate)
        audit["candidate_title"] = str(candidate.get("title") or "")
        audits.append(audit)
        accepted_by_file = {
            str(Path(item.get("file", "")).resolve()): item
            for item in audit.get("accepted", [])
            if isinstance(item, dict) and item.get("file")
        }
        assets: list[dict[str, Any]] = []
        for value in audit.get("downloaded", []):
            path = Path(value)
            if not path.is_file():
                continue
            try:
                with Image.open(path) as image:
                    signature = average_hash(image.convert("RGB"))
                if any((signature ^ previous).bit_count() <= 4 for previous in signatures):
                    continue
                signatures.append(signature)
            except Exception:
                continue
            record = accepted_by_file.get(str(path.resolve()), {})
            assets.append({
                "path": path,
                "file": str(path.resolve()),
                "url": record.get("url"),
                "candidate_id": candidate_key(candidate),
                "candidate_title": str(candidate.get("title") or ""),
                "candidate_index": candidate_index,
            })
        if assets:
            validated.append({
                "candidate": candidate,
                "images": assets,
                "rank_score": float(
                    candidate.get("_reference_review_score")
                    or candidate.get("_retrieval_score")
                    or candidate.get("final_score")
                    or 0
                ),
                "visual_score": None,
            })

    if not validated:
        last = audits[-1] if audits else {}
        save_json(destination.parent / "reference_downloads.json", {
            "attempted_candidates": audits,
            "valid_external_image_count": 0,
            "target_count": REFERENCE_COUNT,
            "selected_images": [],
            "failures": last.get("failures", []),
        })
        raise ExternalReferenceUnavailable("候选池已耗尽且没有任何一张通过校验的外部商品图")

    input_features = []
    feature_failures: list[dict[str, str]] = []
    if input_images:
        from app.vision.image_features import extract_image_features

        for path in input_images:
            try:
                with Image.open(path) as image:
                    input_features.append(extract_image_features(image))
            except Exception as error:
                feature_failures.append({"path": str(path), "reason": str(error)[:300]})
    rank_values = [item["rank_score"] for item in validated]
    low, high = min(rank_values), max(rank_values)
    for item in validated:
        item["rank_normalized"] = (item["rank_score"] - low) / (high - low) if high > low else 1.0
        if input_features:
            from app.vision.image_features import compare_image_sets, extract_image_features

            candidate_features = []
            for asset in item["images"]:
                try:
                    with Image.open(asset["path"]) as image:
                        candidate_features.append(extract_image_features(image))
                except Exception:
                    continue
            if candidate_features:
                item["visual_score"] = compare_image_sets(input_features, candidate_features)
        visual = item["visual_score"]
        item["composite_score"] = (
            0.65 * item["rank_normalized"] + 0.35 * float(visual["score"])
            if isinstance(visual, dict) else item["rank_normalized"]
        )
    validated.sort(key=lambda item: item["composite_score"], reverse=True)

    selected: list[dict[str, Any]] = []
    for item in validated:
        for asset in item["images"]:
            selected.append(asset)
            if len(selected) >= REFERENCE_COUNT:
                break
        if len(selected) >= REFERENCE_COUNT:
            break

    selected_top = validated[0]["candidate"]
    candidate_pool = raw_top.get("_reference_candidate_pool")
    if selected_top is not raw_top:
        raw_top.clear()
        raw_top.update(selected_top)
        if isinstance(candidate_pool, list):
            raw_top["_reference_candidate_pool"] = candidate_pool
        raw_top["_retrieval_intent"] = intent_data
    raw_top["_reference_fallback_reason"] = (
        "按候选综合分与输入图轻量视觉相似度选择有有效外部图的商品作为 Top1"
        if input_features else "按候选综合分选择有有效外部图的商品作为 Top1"
    )
    raw_top["_reference_composite_score"] = validated[0]["composite_score"]
    raw_top["_reference_visual_score"] = validated[0]["visual_score"]
    selected_sources = [{key: value for key, value in item.items() if key != "path"} for item in selected]
    raw_top["_reference_selected_images"] = selected_sources
    save_json(destination.parent / "reference_downloads.json", {
        "attempted_candidates": audits,
        "valid_external_image_count": len(selected),
        "target_count": REFERENCE_COUNT,
        "selected_images": selected_sources,
        "top1_candidate_id": candidate_key(raw_top),
        "top1_composite_score": validated[0]["composite_score"],
        "top1_visual_score": validated[0]["visual_score"],
        "input_feature_failures": feature_failures,
        "candidate_scores": [
            {
                "candidate_id": candidate_key(item["candidate"]),
                "candidate_title": str(item["candidate"].get("title") or ""),
                "rank_score": item["rank_score"],
                "visual_score": item["visual_score"],
                "composite_score": item["composite_score"],
                "valid_image_count": len(item["images"]),
            }
            for item in validated
        ],
        "partial_pool_fallback": len(selected) < REFERENCE_COUNT,
    })
    return [item["path"] for item in selected]


def download_single_reference_candidate(
    raw_top: dict[str, Any], destination: Path, source_kind: ProductSourceKind,
) -> dict[str, Any]:
    """下载一个商品候选，并返回尺寸、网络、重复过滤与文件清单。"""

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
                image = ImageOps.exif_transpose(source).convert("RGB")
                width, height = image.size
                if min(width, height) < 280:
                    raise ValueError(f"图片尺寸过小：{width}x{height}")
                signature = average_hash(image)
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


def amazon_original_image_url(url: str) -> str:
    """移除 Amazon 缩略图尺寸修饰符，优先请求原始分辨率图片。"""

    return re.sub(r"\._[^./]+_\.(?=[A-Za-z0-9]+(?:\?|$))", ".", str(url).strip())


def average_hash(image: Image.Image) -> int:
    """生成轻量感知哈希，用于识别同图的缩放、压缩及重复抓取版本。"""

    gray = ImageOps.fit(image.convert("L"), (8, 8), method=Image.Resampling.LANCZOS)
    pixels = list(gray.getdata())
    average = sum(pixels) / len(pixels)
    value = 0
    for pixel in pixels:
        value = (value << 1) | int(pixel >= average)
    return value


def select_diverse_reference_indices(paths: list[Path], count: int) -> list[int]:
    """本地视觉分类不可用时，按清晰度和感知差异选择可用图片。"""

    if not paths:
        return []
    features: list[tuple[int, int, int]] = []
    for index, path in enumerate(paths, 1):
        with Image.open(path) as image:
            features.append((index, image.width * image.height, average_hash(image)))
    selected = [max(features, key=lambda value: value[1])]
    remaining = [item for item in features if item[0] != selected[0][0]]
    while remaining and len(selected) < min(max(count, 1), len(features)):
        next_item = max(
            remaining,
            key=lambda value: (min((value[2] ^ chosen[2]).bit_count() for chosen in selected), value[1]),
        )
        selected.append(next_item)
        remaining.remove(next_item)
    return [item[0] for item in selected]
