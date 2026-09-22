"""批次与单图流程共用的参考图下载、过滤和选择服务。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.importers.vision import select_generation_references
from app.io_utils import save_json
from app.product_sources import ProductSourceKind
from app.product_utils import normalize_product
from app.single_image_generation.workflow import (
    REFERENCE_COUNT,
    _select_diverse_reference_indices,
    download_reference_candidates,
)


def ensure_generation_references(
    *, explicit_paths: list[Path], candidate_file: Path, destination: Path, config: dict[str, str],
    source: ProductSourceKind | str = ProductSourceKind.AMAZON,
) -> list[Path]:
    """优先使用用户风格图，否则从当前商品 Top1 的完整图片集中筛选。"""

    if explicit_paths:
        selected = explicit_paths[:REFERENCE_COUNT]
        save_json(destination / "reference_selection.json", {
            "selection_mode": "user_style_reference",
            "selected_files": [str(path.resolve()) for path in selected],
        })
        return selected
    if not candidate_file.is_file():
        raise RuntimeError("缺少候选商品数据，无法自动补齐参考图")
    candidates: list[dict[str, Any]] = json.loads(candidate_file.read_text(encoding="utf-8"))
    # 不再只按原始 URL 数量挑一个商品；下载服务会依次验证尺寸、响应和视觉
    # 重复，并在当前候选不足三张时继续尝试候选池中的下一名。
    top = next((item for item in candidates if normalize_product(item).image_urls), None)
    if top is None:
        raise RuntimeError("候选商品没有可下载的参考图片")
    top = dict(top)
    top["_reference_candidate_pool"] = [dict(item) for item in candidates if isinstance(item, dict)]
    downloaded = download_reference_candidates(
        top, destination / "reference_candidates", source=source,
    )
    try:
        selection = select_generation_references(downloaded, config, count=REFERENCE_COUNT)
        selection["selection_mode"] = "llm_role_coverage"
    except Exception as error:
        selection = {
            "selected_indices": _select_diverse_reference_indices(downloaded, REFERENCE_COUNT),
            "selection_mode": "local_visual_diversity_fallback",
            "warnings": [f"视觉筛选不可用，已按清晰度和感知差异降级：{str(error)[:300]}"],
        }
    selected = [downloaded[index - 1] for index in selection["selected_indices"]]
    selection["selected_files"] = [str(path.resolve()) for path in selected]
    save_json(destination / "reference_selection.json", selection)
    return selected
