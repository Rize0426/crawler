"""批次与单图流程共用的参考图下载、过滤和选择服务。"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from PIL import Image

from app.config import external_references_enabled, normalize_model_config, reference_review_available, reference_review_connection
from app.importers.vision import select_generation_references
from app.io_utils import save_json
from app.product_sources import ProductSourceKind, TOP_PRODUCT_COUNT, TaobaoCollectionError
from app.product_utils import normalize_product
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited, VisionTransientFailure
from app.http_client import HttpRequestError
from app.pipeline.detail_enrichment import enrich_top1_details
from app.product_sources.amazon.cli import run_browser_collection
from app.vision.candidate_semantics import review_candidate_thumbnails
from app.vision.reference_download import (
    REFERENCE_COUNT,
    download_reference_candidates,
    select_top_candidate_by_thumbnail,
    select_diverse_reference_indices as _select_diverse_reference_indices,
)


REFERENCE_CACHE_VERSION = "top1-gallery-reviewed-v4"


@contextmanager
def optional_generation_references(destination: Path, input_images: list[Path], *, cancel_check=None):
    """Keep acquisition failures auditable without requiring an unrelated reference product."""
    try:
        yield
        selection_path = destination / "reference_selection.json"
        selection = json.loads(selection_path.read_text(encoding="utf-8")) if selection_path.is_file() else {}
        if selection.get("selection_mode") != "input_main_only":
            (destination / "reference_generation_fallback.json").unlink(missing_ok=True)
    except (
        ExternalReferenceUnavailable, TaobaoCollectionError, VisionRateLimited,
        VisionTransientFailure, HttpRequestError,
    ) as error:
        if cancel_check and cancel_check():
            from app.generation.rate_limit import ImageGenerationCancelled

            raise ImageGenerationCancelled("任务已取消")
        if not input_images or not input_images[0].is_file():
            raise
        selection = {
            "selection_mode": "input_main_only", "selected_indices": [],
            "selected_files": [], "selected_sources": [], "external_product_reference_count": 0,
            "fallback_reason": str(error)[:500],
            "fallback_code": getattr(error, "code", type(error).__name__),
        }
        save_json(destination / "reference_generation_fallback.json", selection)
        save_json(destination / "reference_selection.json", selection)
        save_json(destination / "top1.json", {
            "source": "input_main_only", "reference_selected_images": [],
            "valid_reference_image_count": 0, "reference_fallback_reason": str(error)[:500],
        })
        (destination / "reference_preparation_cache.json").unlink(missing_ok=True)


def reference_supplement_reviewer(
    top: dict[str, Any], input_images: list[Path], config: dict[str, str], destination: Path,
):
    """Review gallery content, which may differ from a listing's reviewed main image."""
    if not input_images or not reference_review_available(config):
        return None
    round_index = 0

    def review(paths: list[Path]) -> dict[str, Any]:
        nonlocal round_index
        round_index += 1
        return review_candidate_thumbnails(
            input_images=input_images,
            candidates=[{
                "candidate_index": index, "candidate_id": str(top.get("id") or top.get("asin") or ""),
                "candidate_title": str(top.get("title") or ""),
                "candidate_categories": top.get("categories", []),
                "candidate_description": str(top.get("summary") or top.get("description") or "")[:1800],
                "thumbnail_file": str(path),
            } for index, path in enumerate(paths, 1)],
            description=top.get("_retrieval_intent") or {}, config=config,
            destination=destination / f"round_{round_index}",
            comparison_mode="reference_gallery",
        )

    return review


def select_reference_top(
    candidates: list[dict[str, Any]], input_images: list[Path], destination: Path,
    *, source: ProductSourceKind | str, intent: dict[str, Any],
    semantic_reviewer, download_one=None, selector=None,
) -> dict[str, Any]:
    """Recover failed image sources once, without relaxing candidate comparison."""

    def select(pool):
        return (selector or select_top_candidate_by_thumbnail)(
            pool, input_images, destination, source=source,
            semantic_reviewer=semantic_reviewer,
            require_semantic_review=bool(input_images),
            download_one=download_one,
        )

    try:
        return select(candidates)
    except ExternalReferenceUnavailable:
        # No repeat of a browser search already exhausted during collection.
        if (
            ProductSourceKind(source) != ProductSourceKind.AMAZON
            or (destination.parent / "browser_search_audit.json").exists()
            or not intent
            or (input_images and semantic_reviewer is None)
        ):
            raise
        from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible
        from app.pipeline.search import dedupe_products, strict_relevance

        fields = RetrievalIntent.__dataclass_fields__
        retrieval_intent = RetrievalIntent(**{key: value for key, value in intent.items() if key in fields})
        queries = retrieval_intent.queries()[:2]
        if not queries:
            raise
        recovered, audit = run_browser_collection(
            destination.parent, queries, details=0, pages=2,
            eligibility={key: value for key, value in intent.items() if key in fields},
        )
        save_json(destination.parent / "reference_recovery_audit.json", audit)
        failed_urls = {
            str(item.get("id") or item.get("asin") or item.get("url") or ""): set(normalize_product(item).image_urls)
            for item in candidates
        }
        recovered = [
            item for item in dedupe_products(recovered)
            if set(normalize_product(item).image_urls) - failed_urls.get(
                str(item.get("id") or item.get("asin") or item.get("url") or ""), set(),
            )
            and candidate_is_eligible(
                item, retrieval_intent,
                strict_match=lambda record, query: strict_relevance(
                    record, query, language=retrieval_intent.language,
                ),
            )
        ]
        if not recovered:
            raise
        return select(recovered[:TOP_PRODUCT_COUNT])


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reference_cache_fingerprint(
    *, explicit_paths: list[Path], candidate_file: Path, source: ProductSourceKind | str,
    input_images: list[Path], config: dict[str, str] | None = None,
) -> str:
    intent_path = candidate_file.parent / "retrieval_intent.json"

    def evidence(paths: list[Path]) -> list[dict[str, str]]:
        return [
            {"path": str(path.resolve()), "sha256": _file_sha256(path)}
            for path in paths if path.is_file()
        ]

    payload = {
        "version": REFERENCE_CACHE_VERSION,
        "source": ProductSourceKind(source).value,
        "candidate_pool_sha256": _file_sha256(candidate_file) if candidate_file.is_file() else None,
        "retrieval_intent_sha256": _file_sha256(intent_path) if intent_path.is_file() else None,
        "input_images": evidence(input_images),
        "explicit_paths": evidence(explicit_paths),
    }
    if config and normalize_model_config(config).get("AIHUB_REFERENCE_REVIEW_PROVIDER") == "product_processing":
        endpoint, _, models, style, provider = reference_review_connection(config)
        payload["review_service"] = {"endpoint": endpoint, "models": models, "style": style, "provider": provider}
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _cached_references(destination: Path, fingerprint: str) -> list[Path] | None:
    cache_path = destination / "reference_preparation_cache.json"
    top1_path = destination / "top1.json"
    selection_path = destination / "reference_selection.json"
    if not all(path.is_file() for path in (cache_path, top1_path, selection_path)):
        return None
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
        if cache.get("version") != REFERENCE_CACHE_VERSION or cache.get("fingerprint") != fingerprint:
            return None
        selected = [Path(str(path)) for path in selection.get("selected_files", [])]
        if not selected or any(not path.is_file() for path in selected):
            return None
        if cache.get("selected_files") != [str(path.resolve()) for path in selected]:
            return None
        if cache.get("selected_sha256") != [_file_sha256(path) for path in selected]:
            return None
        for path in selected:
            with Image.open(path) as image:
                image.verify()
        return selected
    except (OSError, TypeError, ValueError):
        return None


def ensure_generation_references(
    *, explicit_paths: list[Path], candidate_file: Path, destination: Path, config: dict[str, str],
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    input_images: list[Path] | None = None,
    cancel_check=None,
) -> list[Path]:
    from app.generation.rate_limit import product_image_generation_lock

    if not external_references_enabled(config):
        selection = {"selection_mode": "input_main_only", "selected_files": [], "selected_sources": [],
                     "selected_indices": [], "fallback_reason": "external_references_disabled"}
        save_json(destination / "reference_selection.json", selection)
        save_json(destination / "top1.json", {"source": "input_main_only"})
        return []
    identity = hashlib.sha256(str(destination.resolve()).encode("utf-8")).hexdigest()
    with product_image_generation_lock(
        f"reference-preparation:{identity}", timeout=1800, cancel_check=cancel_check,
    ):
        if cancel_check and cancel_check():
            from app.generation.rate_limit import ImageGenerationCancelled

            raise ImageGenerationCancelled("任务已取消")
        fingerprint = _reference_cache_fingerprint(
            explicit_paths=explicit_paths, candidate_file=candidate_file,
            source=source, input_images=input_images or [], config=config,
        )
        fallback_path = destination / "reference_generation_fallback.json"
        if fallback_path.is_file():
            reusable = False
            try:
                fallback = json.loads(fallback_path.read_text(encoding="utf-8"))
                reusable = (
                    fallback.get("version") == REFERENCE_CACHE_VERSION
                    and fallback.get("fingerprint") == fingerprint
                )
                # Bind pre-cache fallback decisions only when all original evidence is unchanged.
                if not fallback.get("fingerprint"):
                    audit = json.loads((destination / "image_input_audit.json").read_text(encoding="utf-8"))
                    evidence = [*(input_images or []), *explicit_paths, candidate_file,
                                candidate_file.parent / "retrieval_intent.json"]
                    reusable = bool(
                        input_images and not explicit_paths
                        and Path(str(audit.get("main") or "")).resolve() == input_images[0].resolve()
                        and audit.get("reference_role") == "input_main_only"
                        and audit.get("product_source") == ProductSourceKind(source).value
                        and all(path.stat().st_mtime_ns <= fallback_path.stat().st_mtime_ns
                                for path in evidence if path.is_file())
                    )
                reusable = bool(
                    reusable and fallback.get("selection_mode") == "input_main_only"
                    and input_images and input_images[0].is_file()
                )
            except (OSError, TypeError, ValueError, AttributeError):
                reusable = False
            if reusable:
                fallback.update(version=REFERENCE_CACHE_VERSION, fingerprint=fingerprint)
                save_json(fallback_path, fallback)
                save_json(destination / "reference_selection.json", fallback)
                return []
        prepared: list[Path] = []
        with optional_generation_references(destination, input_images or [], cancel_check=cancel_check):
            prepared = _ensure_generation_references(
                explicit_paths=explicit_paths, candidate_file=candidate_file, destination=destination,
                config=config, source=source, input_images=input_images,
            )
        if not prepared and fallback_path.is_file():
            fallback = json.loads(fallback_path.read_text(encoding="utf-8"))
            fallback.update(version=REFERENCE_CACHE_VERSION, fingerprint=fingerprint)
            save_json(fallback_path, fallback)
        return prepared


def _ensure_generation_references(
    *, explicit_paths: list[Path], candidate_file: Path, destination: Path, config: dict[str, str],
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    input_images: list[Path] | None = None,
) -> list[Path]:
    """组合合格外部商品图；显式风格图仅作为补充，不替代商品来源门槛。"""

    if not candidate_file.is_file():
        destination.mkdir(parents=True, exist_ok=True)
        save_json(destination / "reference_downloads.json", {
            "attempted_candidates": [], "valid_external_image_count": 0,
            "target_count": REFERENCE_COUNT, "selected_images": [],
            "failures": [{"reason": "missing_candidate_file", "path": str(candidate_file)}],
        })
        raise ExternalReferenceUnavailable(
            "缺少候选商品数据，无法自动补齐外部商品参考图", code="REFERENCE_CANDIDATES_MISSING",
        )
    valid_inputs = [Path(path) for path in (input_images or []) if Path(path).is_file()]
    valid_explicit_paths = [Path(path) for path in explicit_paths if Path(path).is_file()]
    fingerprint = _reference_cache_fingerprint(
        explicit_paths=valid_explicit_paths, candidate_file=candidate_file,
        source=source, input_images=valid_inputs, config=config,
    )
    cached = _cached_references(destination, fingerprint)
    if cached is not None:
        return cached
    loaded_candidates = json.loads(candidate_file.read_text(encoding="utf-8"))
    candidates = [
        dict(item) for item in loaded_candidates if isinstance(item, dict)
    ][:TOP_PRODUCT_COUNT] if isinstance(loaded_candidates, list) else []
    # 从完整排序池首项开始，确保无图候选也进入耗尽审计。
    if not candidates:
        destination.mkdir(parents=True, exist_ok=True)
        save_json(destination / "reference_downloads.json", {
            "attempted_candidates": [], "valid_external_image_count": 0,
            "target_count": REFERENCE_COUNT, "selected_images": [],
            "failures": [{"reason": "empty_candidate_pool"}],
        })
        raise ExternalReferenceUnavailable(
            "候选池为空，无法获取外部商品参考图", code="REFERENCE_CANDIDATES_EMPTY",
        )
    intent_data: dict[str, Any] = {}
    intent_path = candidate_file.parent / "retrieval_intent.json"
    if intent_path.is_file():
        loaded_intent = json.loads(intent_path.read_text(encoding="utf-8"))
        intent_data = loaded_intent if isinstance(loaded_intent, dict) else {}
    semantic_reviewer = None
    if reference_review_available(config) and valid_inputs:
        semantic_reviewer = lambda reviewable: review_candidate_thumbnails(
            input_images=valid_inputs,
            candidates=reviewable,
            description=intent_data,
            config=config,
            destination=destination / "reference_top10_thumbnails",
        )
    if semantic_reviewer is not None:
        top = select_reference_top(
            candidates,
            valid_inputs,
            destination / "reference_top10_thumbnails",
            source=source,
            semantic_reviewer=semantic_reviewer,
            intent=intent_data,
        )
        selected_key = str(top.get("id") or top.get("asin") or top.get("url") or "")
        ordered_candidates = [top, *[
            item for item in candidates
            if str(item.get("id") or item.get("asin") or item.get("url") or "") != selected_key
        ]]
    else:
        if valid_inputs:
            # 在线生图有输入商品图时，候选身份必须经过共享语义门禁；
            # 配置缺失不能静默采用公开排序首项。
            save_json(destination / "top1_selection.json", {
                "selection_mode": "thumbnail_semantic_70_retrieval_20_visual_10",
                "candidate_count": len(candidates),
                "top1_candidate_id": None,
                "selection_error": "在线输入商品图存在，但未配置可用的 Top1 视觉语义复核服务",
            })
            raise ExternalReferenceUnavailable("缺少 Top1 视觉语义复核服务，已停止选择低置信度参考商品")
        top = candidates[0]
        ordered_candidates = candidates
    top = dict(top)
    if len(set(normalize_product(top).image_urls)) < REFERENCE_COUNT and top.get("url"):
        enriched, detail_audit, budget_audit, detail_error = enrich_top1_details(
            top, source=source, output_dir=destination,
        )
        # Enrichment may add fields, but must not erase the reviewed identity or image.
        if str(enriched.get("id") or enriched.get("asin") or "") == str(top.get("id") or top.get("asin") or ""):
            top = {
                **top, **enriched,
                **{key: value for key, value in top.items() if key.startswith("_")},
            }
        save_json(destination / "detail_navigation_audit.json", budget_audit)
        if detail_audit is not None:
            save_json(destination / "reference_detail_audit.json", detail_audit)
        if detail_error:
            save_json(destination / "reference_detail_failure.json", {"error": detail_error})
    top["_reference_candidate_pool"] = [dict(item) for item in ordered_candidates]
    if intent_data:
        top["_retrieval_intent"] = {
            key: intent_data.get(key)
            for key in (
                "category_hypotheses", "must_have_terms", "optional_terms", "hard_exclusions",
                "approximate_reference_categories", "core_queries", "synonym_queries",
                "scenario_queries", "language",
            )
        }
    downloaded = download_reference_candidates(
        top, destination / "reference_candidates", source=source, input_images=input_images,
        supplement_reviewer=reference_supplement_reviewer(
            top, valid_inputs, config, destination / "reference_gallery_review",
        ),
    )
    count = min(REFERENCE_COUNT, len(downloaded))
    try:
        selection = select_generation_references(downloaded, config, count=count)
    except Exception as error:
        selection = {
            "selected_indices": _select_diverse_reference_indices(downloaded, count),
            "selection_mode": "local_visual_diversity_fallback",
            "warnings": [f"视觉筛选不可用，已按清晰度和感知差异降级：{str(error)[:300]}"],
        }
    selected_product_paths = [downloaded[index - 1] for index in selection["selected_indices"]]
    selected = list(selected_product_paths)
    if explicit_paths and selected_product_paths:
        style_paths = [path for path in explicit_paths if path.is_file() and path not in selected_product_paths]
        style_paths = style_paths[:min(len(style_paths), REFERENCE_COUNT - 1)]
        selected_product_paths = selected_product_paths[:REFERENCE_COUNT - len(style_paths)]
        selected = style_paths + selected_product_paths
        if style_paths:
            selection["selection_mode"] = "explicit_style_plus_external_product"
    selected_external_count = len(selected_product_paths)
    selection["selected_files"] = [str(path.resolve()) for path in selected]
    source_by_path = {
        item["file"]: item for item in top.get("_reference_selected_images", [])
        if isinstance(item, dict) and item.get("file")
    }
    selection["selected_sources"] = [
        source_by_path.get(str(path.resolve()), {"file": str(path.resolve()), "source": "explicit_style_reference"})
        for path in selected
    ]
    selection["external_product_reference_count"] = selected_external_count
    selected_product_sources = [
        item for item in selection["selected_sources"]
        if item.get("candidate_id") and item.get("url")
    ]
    top["_reference_selected_images"] = selected_product_sources
    top1_payload = {
        **asdict(normalize_product(top)),
        "source": ProductSourceKind(source).value,
        "_retrieval_score": top.get("_retrieval_score"),
        "final_score": top.get("final_score", top.get("_retrieval_score", 0)),
        "image_similarity": top.get("image_similarity"),
        "image_similarity_audit": top.get("image_similarity_audit"),
        "reference_composite_score": top.get("_reference_composite_score"),
        "reference_visual_score": top.get("_reference_visual_score"),
        "reference_semantic_review": top.get("_reference_semantic_review"),
        "reference_fallback_reason": top.get("_reference_fallback_reason"),
        "reference_selected_images": selected_product_sources,
        "valid_reference_image_count": selected_external_count,
    }
    save_json(destination / "top1.json", top1_payload)
    save_json(destination / "reference_selection.json", selection)
    save_json(destination / "reference_preparation_cache.json", {
        "version": REFERENCE_CACHE_VERSION,
        "fingerprint": fingerprint,
        "selected_files": [str(path.resolve()) for path in selected],
        "selected_sha256": [_file_sha256(path) for path in selected],
    })
    return selected
