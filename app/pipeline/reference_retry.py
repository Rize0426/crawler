"""Choose recovery boundaries without invalidating successful product or image work."""

import json
from pathlib import Path


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def reference_retry_scope(output: Path, error_code: str | None, previous_scope: str | None = None) -> str | None:
    """Legacy generic failures require persisted reference evidence, never message matching."""
    reference_codes = {
        "REFERENCE_CANDIDATES_MISSING", "REFERENCE_CANDIDATES_EMPTY",
        "REFERENCE_DOWNLOAD_FAILED", "EXTERNAL_REFERENCE_UNAVAILABLE",
    }
    fallback = _read(output / "reference_generation_fallback.json")
    if error_code not in reference_codes and isinstance(fallback, dict) and fallback.get("selection_mode") == "input_main_only":
        return None
    audit = _read(output / "reference_downloads.json")
    reasons = {
        item.get("reason") for item in (audit.get("failures") or [])
        if isinstance(item, dict)
    } if isinstance(audit, dict) else set()
    legacy = error_code == "IMAGE_GENERATION_REQUEST_FAILED" and isinstance(audit, dict) and (
        bool(reasons & {"missing_candidate_file", "empty_candidate_pool", "candidate_pool_exhausted"})
        or (audit.get("valid_external_image_count") == 0 and bool(audit.get("attempted_candidates")))
    )
    if error_code not in reference_codes and not legacy:
        return None
    candidates = _read(output / "reference_candidate_pool.json")
    if not isinstance(candidates, list) or not candidates:
        return "candidates"
    if "candidate_pool_exhausted" in reasons or (
        previous_scope == "references" and (error_code == "REFERENCE_DOWNLOAD_FAILED" or legacy)
    ):
        return "candidates"
    return "references"


def invalidate_reference_retry(output: Path, scope: str) -> None:
    """Remove only stage manifests and reference selection caches; retain all images and IDs."""
    if scope not in {"candidates", "references"}:
        raise ValueError("Unknown reference retry scope")
    files = [
        "reference_preparation_cache.json", "reference_selection.json",
        "reference_downloads.json", "reference_generation_fallback.json", "manifests/generate_images.json",
    ]
    if scope == "candidates":
        files.extend([
            "manifests/collect_candidates.json", "manifests/rank_candidates.json",
            "reference_candidate_pool.json",
        ])
    for name in files:
        (output / name).unlink(missing_ok=True)


def apply_reference_retry(db, product, output: Path) -> None:
    """Run under the worker's product lock, before it skips successful stages."""
    from sqlalchemy import select
    from app.db.models import BatchRecord, PipelineStepRecord

    snapshot = dict(product.stage_snapshot or {})
    scope = snapshot.get("reference_retry_scope")
    if scope not in {"candidates", "references"}:
        return
    names = ["generate_images"]
    if scope == "candidates":
        names.extend(["collect_candidates", "rank_candidates"])
    batch = db.get(BatchRecord, product.batch_id)
    steps = db.scalars(select(PipelineStepRecord).where(
        PipelineStepRecord.product_id == product.id,
        PipelineStepRecord.name.in_(names),
        PipelineStepRecord.config_version == (batch.config_version if batch else "v1"),
    ).with_for_update()).all()
    invalidate_reference_retry(output, scope)
    for step in steps:
        step.status = "pending"
        step.finished_at = None
        step.error_code = None
        step.error_message = None
    snapshot.pop("reference_retry_scope", None)
    snapshot["last_reference_retry_scope"] = scope
    product.stage_snapshot = snapshot
    db.commit()
