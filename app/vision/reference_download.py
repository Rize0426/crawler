"""商品缩略图比较、Top1 参考图下载与来源审计。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from app.http_client import USER_AGENT, _retry_delay
from app.io_utils import save_json
from app.product_sources import ProductSourceKind, TOP_PRODUCT_COUNT, default_adapters
from app.product_utils import normalize_product
from app.vision.contracts import ExternalReferenceUnavailable
from app.io_utils import atomic_output_path
from app.vision.image_download import (
    THUMBNAIL_CONCURRENCY, cached_image_payload, image_download_slot,
)


REFERENCE_COUNT = 3
MAX_THUMBNAIL_URLS = 3
PUBLIC_RANK_WEIGHT = 0.20
VISUAL_SIMILARITY_WEIGHT = 0.10
SEMANTIC_SIMILARITY_WEIGHT = 0.70
FALLBACK_PUBLIC_RANK_WEIGHT = 0.40
FALLBACK_VISUAL_SIMILARITY_WEIGHT = 0.60


def candidate_key(raw: dict[str, Any]) -> str:
    """返回候选的稳定键，避免同一商品因多个查询重复下载。"""

    return str(raw.get("id") or raw.get("asin") or raw.get("url") or "").strip()


def _selection_score_weights(selection_mode: str) -> dict[str, float]:
    """返回与实际选择模式一致的权重审计。"""

    if selection_mode in {
        "thumbnail_semantic_70_retrieval_20_visual_10",
        "thumbnail_semantic_best_available_degraded",
    }:
        return {
            "semantic_similarity": SEMANTIC_SIMILARITY_WEIGHT,
            "public_rank": PUBLIC_RANK_WEIGHT,
            "visual_similarity": VISUAL_SIMILARITY_WEIGHT,
        }
    return {
        "public_rank": FALLBACK_PUBLIC_RANK_WEIGHT,
        "visual_similarity": FALLBACK_VISUAL_SIMILARITY_WEIGHT,
    }


def select_top_candidate_by_thumbnail(
    candidates: list[dict[str, Any]],
    input_images: list[Path],
    destination: Path,
    *,
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    download_one: Callable[[dict[str, Any], Path, ProductSourceKind], dict[str, Any]] | None = None,
    semantic_reviewer: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
    require_semantic_review: bool = False,
) -> dict[str, Any]:
    """下载 Top10 缩略图，并按主体语义、检索证据和低层视觉选择 Top1。

    在线生图且有输入商品图时，调用方应设置 ``require_semantic_review``，
    防止视觉服务配置缺失时静默退回旧的低层特征排序。
    """

    ranked_candidates = candidates[:TOP_PRODUCT_COUNT]
    if not ranked_candidates:
        raise ExternalReferenceUnavailable("没有可供缩略图视觉比较的商品候选")

    from app.vision.image_features import compare_image_sets, extract_image_features

    input_features = []
    input_feature_failures: list[dict[str, str]] = []
    for path in input_images:
        try:
            with Image.open(path) as image:
                input_features.append(extract_image_features(image))
        except Exception as error:
            input_feature_failures.append({"path": str(path), "reason": str(error)[:300]})

    public_scores = [
        float(
            candidate.get("_public_rank_score")
            if candidate.get("_public_rank_score") is not None
            else candidate.get("_retrieval_score") or candidate.get("final_score") or 0
        )
        for candidate in ranked_candidates
    ]
    # 检索分是排序证据而非概率；直接限制到 0~1，避免候选池内部 min-max
    # 把很小的实际差异放大成决定 Top1 的假信号。
    rank_normalized = [min(1.0, max(0.0, score)) for score in public_scores]

    downloader = download_one or download_single_reference_candidate
    for candidate in ranked_candidates:
        candidate["_reference_image_cache"] = str((destination.parent / ".reference_image_cache").resolve())
    def download_thumbnail(entry: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        index, candidate = entry
        audit: dict[str, Any] = {
            "candidate_url_count": 0, "downloaded": [], "accepted": [], "failures": [],
        }
        urls = list(dict.fromkeys(normalize_product(candidate).image_urls))[:MAX_THUMBNAIL_URLS]
        for url in urls:
            thumbnail_candidate = _thumbnail_only_candidate({
                **candidate, "designExtension": {"design_pictures": [url]},
            })
            try:
                attempt_audit = downloader(
                    thumbnail_candidate,
                    destination / f"candidate_{index:02d}",
                    ProductSourceKind(source),
                )
            except Exception as error:
                attempt_audit = {"downloaded": [], "accepted": [], "failures": [{"error": str(error)[:300]}]}
            audit["candidate_url_count"] += 1
            audit["failures"].extend(attempt_audit.get("failures", []))
            for value in attempt_audit.get("downloaded", []):
                try:
                    with Image.open(value) as image:
                        image.load()
                        if min(image.size) < 280:
                            raise ValueError("候选参考图尺寸不足 280 像素")
                    audit["downloaded"].append(value)
                    audit["accepted"].extend(attempt_audit.get("accepted", []))
                    return audit
                except (OSError, ValueError, SyntaxError) as error:
                    audit["failures"].append({"file": str(value), "error": str(error)[:300]})
        if not urls:
            audit["failures"].append({"error": "搜索卡片没有缩略图"})
        return audit

    with ThreadPoolExecutor(max_workers=THUMBNAIL_CONCURRENCY) as executor:
        thumbnail_audits = list(executor.map(
            download_thumbnail, enumerate(ranked_candidates, 1),
        ))
    score_records: list[dict[str, Any]] = []
    for index, (candidate, public_score, normalized_score, audit) in enumerate(
        zip(ranked_candidates, public_scores, rank_normalized, thumbnail_audits), 1,
    ):
        visual_score: dict[str, Any] | None = None
        thumbnail_file = ""
        downloaded = audit.get("downloaded", [])
        if downloaded:
            path = Path(str(downloaded[0]))
            if path.is_file():
                thumbnail_file = str(path.resolve())
        if input_features and thumbnail_file:
            path = Path(thumbnail_file)
            try:
                with Image.open(path) as image:
                    visual_score = compare_image_sets(input_features, [extract_image_features(image)])
            except Exception as error:
                audit.setdefault("failures", []).append({
                    "file": str(path), "error": f"缩略图特征提取失败：{str(error)[:300]}",
                })

        score_records.append({
            "candidate": candidate,
            "candidate_id": candidate_key(candidate),
            "candidate_title": str(candidate.get("title") or ""),
            "candidate_index": index,
            "public_rank_score": public_score,
            "public_rank_normalized": normalized_score,
            "visual_score": visual_score,
            "thumbnail_file": thumbnail_file,
            "thumbnail_audit": audit,
        })

    visually_scored = [item for item in score_records if isinstance(item["visual_score"], dict)]
    semantic_audit: dict[str, Any] | None = None
    semantic_by_index: dict[int, dict[str, Any]] = {}

    def save_selection_audit(
        mode: str, selected_record: dict[str, Any] | None = None, error: str = "",
    ) -> None:
        """无论成功或失败都保存逐候选分项，避免只留下空结果。"""

        ordered_scores = sorted(
            score_records,
            key=lambda item: float(item["composite_score"])
            if item.get("composite_score") is not None else -1.0,
            reverse=True,
        )
        selected_candidate = selected_record.get("candidate") if selected_record else None
        save_json(destination.parent / "top1_selection.json", {
            "selection_mode": mode,
            "candidate_limit": TOP_PRODUCT_COUNT,
            "candidate_count": len(ranked_candidates),
            "thumbnail_limit_per_candidate": 1,
            "thumbnail_url_attempt_limit": MAX_THUMBNAIL_URLS,
            "thumbnail_download_concurrency": THUMBNAIL_CONCURRENCY,
            "score_weights": _selection_score_weights(mode),
            "top1_candidate_id": candidate_key(selected_candidate) if selected_candidate else None,
            "top1_composite_score": selected_record.get("composite_score") if selected_record else None,
            "top1_visual_score": selected_record.get("visual_score") if selected_record else None,
            "top1_semantic_review": selected_record.get("semantic_review") if selected_record else None,
            "semantic_review": semantic_audit,
            "selection_error": error or None,
            "input_feature_failures": input_feature_failures,
            "candidate_scores": [
                {key: value for key, value in item.items() if key != "candidate"}
                for item in ordered_scores
            ],
        })

    if semantic_reviewer is None and require_semantic_review:
        for item in score_records:
            item["semantic_review"] = None
            item["semantic_gate"] = {"passed": False, "reasons": ["semantic_review_unavailable"]}
            item["composite_score"] = None
        save_selection_audit(
            "thumbnail_semantic_70_retrieval_20_visual_10",
            error="在线输入商品图存在，但未配置可用的 Top1 视觉语义复核服务",
        )
        raise ExternalReferenceUnavailable("缺少 Top1 视觉语义复核服务，已停止选择低置信度参考商品")

    if semantic_reviewer is not None:
        reviewable = [
            {
                "candidate_index": item["candidate_index"],
                "candidate_id": item["candidate_id"],
                "candidate_title": item["candidate_title"],
                "candidate_categories": item["candidate"].get("categories", []),
                "candidate_description": str(
                    item["candidate"].get("summary") or item["candidate"].get("bullet_text")
                    or item["candidate"].get("description") or ""
                )[:1800],
                "thumbnail_file": item["thumbnail_file"],
            }
            for item in score_records
            if item["thumbnail_file"]
        ]
        if not reviewable:
            for item in score_records:
                item["semantic_review"] = None
                item["composite_score"] = None
            save_selection_audit(
                "thumbnail_semantic_70_retrieval_20_visual_10",
                error="Top1 候选均没有可供视觉语义复核的缩略图",
            )
            raise ExternalReferenceUnavailable("Top1 候选均没有可供视觉语义复核的缩略图")
        try:
            semantic_audit = semantic_reviewer(reviewable)
        except Exception as error:
            for item in score_records:
                item["semantic_review"] = None
                item["composite_score"] = None
            save_selection_audit(
                "thumbnail_semantic_70_retrieval_20_visual_10",
                error=f"{type(error).__name__}: {str(error)[:500]}",
            )
            raise
        semantic_by_index = {
            int(item["candidate_index"]): item
            for item in semantic_audit.get("candidates", [])
            if isinstance(item, dict) and item.get("candidate_index") is not None
        }
        selection_mode = "thumbnail_semantic_70_retrieval_20_visual_10"
        eligible = []
        for item in score_records:
            semantic = semantic_by_index.get(item["candidate_index"])
            item["semantic_review"] = semantic
            gate_reasons: list[str] = []
            if not semantic:
                gate_reasons.append("missing_semantic_review")
            else:
                if not semantic.get("same_product_type"):
                    gate_reasons.append("different_product_type")
                if not semantic.get("reference_usable"):
                    gate_reasons.append("reference_not_usable")
                if semantic.get("hard_conflict"):
                    gate_reasons.append("hard_conflict")
                if float(semantic.get("category_match") or 0) < 0.60:
                    gate_reasons.append("category_match_below_0_60")
                if float(semantic.get("structure_match") or 0) < 0.50:
                    gate_reasons.append("structure_match_below_0_50")
                if float(semantic.get("semantic_score") or 0) < 0.60:
                    gate_reasons.append("semantic_score_below_0_60")
            item["semantic_gate"] = {
                "passed": not gate_reasons,
                "reasons": gate_reasons,
            }
            if gate_reasons:
                item["composite_score"] = None
                continue
            visual = item["visual_score"]
            visual_score = float(visual["score"]) if isinstance(visual, dict) else 0.0
            visual_weight = VISUAL_SIMILARITY_WEIGHT if isinstance(visual, dict) else 0.0
            weight_total = SEMANTIC_SIMILARITY_WEIGHT + PUBLIC_RANK_WEIGHT + visual_weight
            item["composite_score"] = (
                SEMANTIC_SIMILARITY_WEIGHT * float(semantic["semantic_score"])
                + PUBLIC_RANK_WEIGHT * item["public_rank_normalized"]
                + visual_weight * visual_score
            ) / weight_total
            eligible.append(item)
        if not eligible:
            # 召回池可能只有近似品，不能因严格门槛把整个 Top10 变成空集。
            # 只在每个候选都已完成语义复核后启用降级，并把风险写入审计，
            # 让后续生图知道这是“最佳可用”而非严格同品类参考。
            fallback = [
                item for item in score_records
                if item.get("semantic_review") and item["thumbnail_file"]
            ]
            non_conflicting = [
                item for item in fallback if not item["semantic_review"].get("hard_conflict")
            ]
            usable = [
                item for item in non_conflicting if item["semantic_review"].get("reference_usable")
            ]
            fallback = usable or non_conflicting or fallback
            if not fallback:
                save_selection_audit(
                    selection_mode,
                    error="视觉语义复核未返回任何可评分候选",
                )
                raise ExternalReferenceUnavailable("视觉语义复核未返回任何可评分候选")
            selection_mode = "thumbnail_semantic_best_available_degraded"
            for item in fallback:
                semantic = item["semantic_review"]
                visual = item["visual_score"]
                visual_score = float(visual["score"]) if isinstance(visual, dict) else 0.0
                visual_weight = VISUAL_SIMILARITY_WEIGHT if isinstance(visual, dict) else 0.0
                weight_total = SEMANTIC_SIMILARITY_WEIGHT + PUBLIC_RANK_WEIGHT + visual_weight
                item["composite_score"] = (
                    SEMANTIC_SIMILARITY_WEIGHT * float(semantic["semantic_score"])
                    + PUBLIC_RANK_WEIGHT * item["public_rank_normalized"]
                    + visual_weight * visual_score
                ) / weight_total
                gate = item.setdefault("semantic_gate", {"passed": False, "reasons": []})
                gate["passed"] = False
                reasons = list(gate.get("reasons") or [])
                if "degraded_best_available" not in reasons:
                    reasons.append("degraded_best_available")
                gate["reasons"] = reasons
            eligible = fallback
    else:
        selection_mode = "thumbnail_visual_40_60" if input_features and visually_scored else "public_rank_fallback"
        eligible = visually_scored if selection_mode == "thumbnail_visual_40_60" else [
            item for item in score_records if item["thumbnail_file"]
        ]
        for item in score_records:
            visual = item["visual_score"]
            item["semantic_review"] = None
            item["semantic_gate"] = None
            item["composite_score"] = (
                FALLBACK_PUBLIC_RANK_WEIGHT * item["public_rank_normalized"]
                + FALLBACK_VISUAL_SIMILARITY_WEIGHT * float(visual["score"])
                if selection_mode == "thumbnail_visual_40_60" and isinstance(visual, dict)
                else item["public_rank_normalized"]
            )
    eligible = [item for item in eligible if item["thumbnail_file"]]
    if not eligible:
        save_selection_audit(selection_mode, error="没有已下载的可用商品参考图")
        raise ExternalReferenceUnavailable("候选商品没有已下载的可用参考图")
    eligible.sort(key=lambda item: item["composite_score"], reverse=True)
    selected_record = eligible[0]
    selected = selected_record["candidate"]
    selected["_public_rank_score"] = selected_record["public_rank_score"]
    selected["_reference_composite_score"] = selected_record["composite_score"]
    selected["_reference_visual_score"] = selected_record["visual_score"]
    selected["_reference_semantic_review"] = selected_record.get("semantic_review")
    selected["_top1_selection_mode"] = selection_mode
    selected["_reference_verified_image"] = {
        "file": selected_record["thumbnail_file"],
        "candidate_id": candidate_key(selected),
        "semantic_gate_passed": bool((selected_record.get("semantic_gate") or {}).get("passed")),
        "url": next((
            record.get("url")
            for record in selected_record["thumbnail_audit"].get("accepted", [])
            if record.get("file") and Path(record["file"]).resolve() == Path(selected_record["thumbnail_file"]).resolve()
        ), normalize_product(selected).image_urls[0] if normalize_product(selected).image_urls else ""),
    }
    selected["_reference_fallback_reason"] = (
        "在候选池内以主体语义 70%、检索证据 20%、低层视觉 10% 选择 Top1"
        if selection_mode == "thumbnail_semantic_70_retrieval_20_visual_10"
        else (
            "候选均未达到绝对匹配门槛，已按硬冲突、参考可用性和综合分相对择优 Top1"
            if selection_mode == "thumbnail_semantic_best_available_degraded"
            else (
                "未配置语义复核，按检索证据 40%、低层视觉 60% 选择 Top1"
                if selection_mode == "thumbnail_visual_40_60"
                else "未配置语义复核且缩略图无法比较，按检索证据选择 Top1"
            )
        )
    )

    save_selection_audit(selection_mode, selected_record)
    return selected


def download_reference_candidates(
    raw_top: dict[str, Any],
    destination: Path,
    *,
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    input_images: list[Path] | None = None,
    download_one: Callable[[dict[str, Any], Path, ProductSourceKind], dict[str, Any]] | None = None,
    supplement_reviewer: Callable[[list[Path]], dict[str, Any]] | None = None,
) -> list[Path]:
    """只下载已选 Top1 的参考图，不从备用候选补图或跨商品拼图。"""
    if raw_top.get("_references_disabled"):
        save_json(destination / "reference_downloads.json", {
            "selection_mode": "input_main_only", "reason": "external_references_disabled",
            "selected_images": [], "valid_external_image_count": 0,
        })
        return []

    source_kind = ProductSourceKind(source)
    downloader = download_one or download_single_reference_candidate
    try:
        audit = downloader(raw_top, destination, source_kind)
    except Exception as error:
        audit = {"downloaded": [], "accepted": [], "failures": [{"error": str(error)[:300]}]}
    verified = raw_top.get("_reference_verified_image") or {}
    if supplement_reviewer is not None and verified.get("file"):
        anchor = Path(verified["file"]).resolve()
        reviewed_files = {str(anchor)}
        supplement_audits: list[dict[str, Any]] = []
        # Retry only rejected gallery entries; keep the reviewed Top1 image throughout.
        for round_index in range(3):
            pending = list(dict.fromkeys(
                Path(value).resolve() for value in audit.get("downloaded", [])
                if str(Path(value).resolve()) not in reviewed_files
            ))
            if not pending:
                break
            reviewed_files.update(str(path) for path in pending)
            try:
                review = supplement_reviewer(pending)
                reviews = {int(item["candidate_index"]): item for item in review["candidates"]}
                approved = {
                    str(path) for index, path in enumerate(pending, 1)
                    if reviews.get(index, {}).get("reference_usable") is True
                    and reviews.get(index, {}).get("same_product_type") is True
                    and reviews.get(index, {}).get("hard_conflict") is False
                }
                supplement_audits.append(review)
            except Exception as error:
                approved = set()
                supplement_audits.append({"error": str(error)[:300]})
            rejected = {str(path) for path in pending} - approved
            rejected_records = [
                item for item in audit.get("accepted", [])
                if str(Path(item.get("file", "")).resolve()) in rejected
            ]
            audit.setdefault("failures", []).extend({
                **item, "error": "Supplemental image identity not verified",
            } for item in rejected_records)
            attempted_urls = {
                item.get("url") for item in [*audit.get("accepted", []), *audit.get("failures", [])]
                if item.get("url")
            }
            audit["downloaded"] = [
                value for value in audit.get("downloaded", [])
                if str(Path(value).resolve()) not in rejected
            ]
            audit["accepted"] = [
                item for item in audit.get("accepted", [])
                if str(Path(item.get("file", "")).resolve()) not in rejected
            ]
            if not rejected or round_index == 2 or "error" in supplement_audits[-1]:
                break
            adapter = default_adapters()[source_kind]
            remaining_urls = [
                url for url in normalize_product(raw_top).image_urls
                if adapter.normalize_image_url(url) not in attempted_urls
                and adapter.normalize_image_url(url) != verified.get("url")
            ]
            if not remaining_urls:
                break
            repair = {
                **raw_top, "image_urls": remaining_urls, "images": remaining_urls,
                "designExtension": {"design_pictures": remaining_urls},
            }
            try:
                extra = downloader(repair, destination / f"repair_{round_index + 1}", source_kind)
            except Exception as error:
                audit.setdefault("failures", []).append({"error": str(error)[:300]})
                break
            for key in ("downloaded", "accepted", "failures"):
                audit.setdefault(key, []).extend(extra.get(key, []))
        audit["supplement_semantic_reviews"] = supplement_audits
    # A reviewed, downloaded image remains usable even when subsequent CDN requests fail.
    if verified.get("candidate_id") == candidate_key(raw_top) and verified.get("file"):
        path = Path(verified["file"])
        if path.is_file() and str(path.resolve()) not in {
            str(Path(value).resolve()) for value in audit.get("downloaded", [])
        }:
            try:
                with Image.open(path) as image:
                    image.load()
                    if min(image.size) < 280:
                        raise ValueError("已复核图片尺寸不足")
                audit.setdefault("downloaded", []).append(str(path.resolve()))
                audit.setdefault("accepted", []).append(dict(verified))
            except (OSError, ValueError, SyntaxError):
                pass
    audit["candidate_index"] = 1
    audit["candidate_id"] = candidate_key(raw_top)
    audit["candidate_title"] = str(raw_top.get("title") or "")
    signatures: list[int] = []
    accepted_by_file = {
        str(Path(item.get("file", "")).resolve()): item
        for item in audit.get("accepted", [])
        if isinstance(item, dict) and item.get("file")
    }
    selected: list[dict[str, Any]] = []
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
        selected.append({
            "path": path,
            "file": str(path.resolve()),
            "url": record.get("url"),
            "candidate_id": candidate_key(raw_top),
            "candidate_title": str(raw_top.get("title") or ""),
            "candidate_index": 1,
        })
        if len(selected) >= REFERENCE_COUNT:
            break

    if not selected:
        save_json(destination.parent / "reference_downloads.json", {
            "attempted_candidates": [audit],
            "candidate_limit": 1,
            "valid_external_image_count": 0,
            "target_count": REFERENCE_COUNT,
            "selected_images": [],
            "top1_candidate_id": candidate_key(raw_top),
            "failures": audit.get("failures", []),
        })
        raise ExternalReferenceUnavailable(
            "已选 Top1 没有任何一张通过校验的外部商品图", code="REFERENCE_DOWNLOAD_FAILED",
        )

    if not raw_top.get("_reference_fallback_reason"):
        raw_top["_reference_fallback_reason"] = "只从公开排名 Top1 下载参考图，不跨商品补图"
    selected_sources = [{key: value for key, value in item.items() if key != "path"} for item in selected]
    raw_top["_reference_selected_images"] = selected_sources
    save_json(destination.parent / "reference_downloads.json", {
        "attempted_candidates": [audit],
        "candidate_limit": 1,
        "score_weights": _selection_score_weights(
            str(raw_top.get("_top1_selection_mode") or "public_rank_fallback")
        ),
        "valid_external_image_count": len(selected),
        "target_count": REFERENCE_COUNT,
        "selected_images": selected_sources,
        "top1_candidate_id": candidate_key(raw_top),
        "top1_composite_score": raw_top.get("_reference_composite_score"),
        "top1_visual_score": raw_top.get("_reference_visual_score"),
        "top1_semantic_review": raw_top.get("_reference_semantic_review"),
        "candidate_scores": [{
            "candidate_id": candidate_key(raw_top),
            "candidate_title": str(raw_top.get("title") or ""),
            "public_rank_score": raw_top.get("_public_rank_score", raw_top.get("_retrieval_score")),
            "visual_score": raw_top.get("_reference_visual_score"),
            "semantic_review": raw_top.get("_reference_semantic_review"),
            "composite_score": raw_top.get("_reference_composite_score"),
            "valid_image_count": len(selected),
        }],
        "partial_pool_fallback": len(selected) < REFERENCE_COUNT,
    })
    return [item["path"] for item in selected]


def _thumbnail_only_candidate(raw: dict[str, Any]) -> dict[str, Any]:
    """复制候选并仅保留首张搜索卡片图片，避免视觉比较触发额外图片请求。"""

    urls = normalize_product(raw).image_urls[:1]
    candidate = dict(raw)
    extension = raw.get("designExtension")
    candidate["designExtension"] = {
        **(extension if isinstance(extension, dict) else {}),
        "design_pictures": urls,
    }
    candidate["image_urls"] = urls
    candidate["images"] = urls
    candidate.pop("_reference_verified_image", None)
    return candidate


def _download_reference_payload(url: str, *, budget_seconds: float = 45) -> tuple[bytes, int]:
    """Retry only transient transfer failures; validate the image afterwards."""

    deadline = time.monotonic() + budget_seconds
    for attempt in range(1, 4):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
            with image_download_slot(wait_seconds=max(0, min(15, deadline - time.monotonic()))):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Image transfer exceeded its retry budget")
                with urlopen(request, timeout=min(15, remaining)) as response:
                    chunks: list[bytes] = []
                    size = 0
                    while True:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Image transfer exceeded its time budget")
                        chunk = response.read1(64 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > 32 * 1024 * 1024:
                            raise ValueError("Reference image exceeds 32 MiB")
                        chunks.append(chunk)
                    return b"".join(chunks), attempt
        except HTTPError as error:
            if attempt == 3 or not (error.code == 429 or 500 <= error.code < 600):
                raise
            delay = min(15, _retry_delay(error.headers.get("Retry-After", ""), 2 ** attempt))
        except (URLError, TimeoutError, OSError, IncompleteRead, RemoteDisconnected):
            if attempt == 3:
                raise
            delay = 2 ** attempt
        if time.monotonic() + delay >= deadline:
            raise TimeoutError("Image transfer exhausted its retry budget")
        time.sleep(delay)
    raise AssertionError("unreachable")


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
    cache_dir = Path(raw_top["_reference_image_cache"]) if raw_top.get("_reference_image_cache") else destination / ".payload_cache"
    verified = raw_top.get("_reference_verified_image") or {}
    verified_url = ""
    if verified.get("candidate_id") == candidate_key(raw_top) and verified.get("file") and verified.get("url"):
        try:
            path = Path(verified["file"]).resolve()
            with Image.open(path) as image:
                image.load()
                width, height = image.size
                if min(width, height) < 280:
                    raise ValueError("已复核参考图尺寸不足")
                signatures.append(average_hash(image.convert("RGB")))
            downloaded.append(path)
            verified_url = str(verified["url"])
            accepted.append({
                "url": verified_url, "file": str(path), "width": width,
                "height": height, "attempts": 0, "cache_hit": True,
            })
        except (OSError, ValueError, SyntaxError):
            pass
    deadline = time.monotonic() + (30 if downloaded else 90)
    consecutive_failures = 0
    for index, url in enumerate(urls, 1):
        if len(downloaded) >= REFERENCE_COUNT:
            break
        if url == verified_url:
            continue
        if time.monotonic() >= deadline:
            failures.append({"url": url, "error": "参考图库补充已达到时间预算"})
            break
        target = destination / f"candidate_{index:02d}.jpg"
        try:
            def fetch_payload(value: str) -> tuple[bytes, int]:
                return _download_reference_payload(
                    value, budget_seconds=max(0, min(45, deadline - time.monotonic())),
                )

            payload, attempts, cache_hit = cached_image_payload(url, cache_dir, fetch_payload)
            with Image.open(BytesIO(payload)) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
                width, height = image.size
                if min(width, height) < 280:
                    raise ValueError(f"图片尺寸过小：{width}x{height}")
                signature = average_hash(image)
                if any((signature ^ previous).bit_count() <= 4 for previous in signatures):
                    failures.append({"url": url, "error": "视觉重复图片", "width": width, "height": height})
                    continue
                with atomic_output_path(target) as temporary:
                    image.save(temporary, format="JPEG", quality=94)
            signatures.append(signature)
            downloaded.append(target)
            accepted.append({"url": url, "file": str(target.resolve()), "width": width, "height": height, "attempts": attempts, "cache_hit": cache_hit})
            consecutive_failures = 0
        except Exception as error:
            target.unlink(missing_ok=True)
            failures.append({"url": url, "error": str(error)[:300]})
            consecutive_failures += 1
            if downloaded and consecutive_failures >= 2:
                break
    return {
        "candidate_url_count": len(urls),
        "downloaded": [str(path.resolve()) for path in downloaded],
        "accepted": accepted,
        "failures": failures,
    }


def amazon_original_image_url(url: str) -> str:
    """移除 Amazon 缩略图尺寸修饰符，优先请求原始分辨率图片。"""

    from app.product_sources.amazon.image_urls import original_image_url

    return original_image_url(url)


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
