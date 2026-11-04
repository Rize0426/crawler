"""Shared image requirements for the cross-border Miaoshou template."""

from pathlib import Path

from PIL import Image

OUTPUT_SIZE = (1024, 1024)
REQUEST_SIZE = "1024x1024"
MAX_BYTES = 2_000_000
SLOTS = (
    "00_product_main_text", "00_product_main_plain", "01_lifestyle_atmosphere",
    "02_detail_closeup", "03_features_function", "04_dimensions_specs",
)


def image_problem(path: str | Path | None) -> str:
    """Validate the actual file, including historical assets used for export."""
    if not path:
        return "缺少可校验的图片文件，请重新生成"
    try:
        source = Path(path)
        if source.stat().st_size > MAX_BYTES:
            return "图片超过 2 MB"
        with Image.open(source) as image:
            width, height = image.size
            image.verify()
        if width != height or width <= 800:
            return f"图片必须为 1:1 且大于 800×800，当前为 {width}×{height}"
    except (OSError, ValueError, Image.DecompressionBombError):
        return "图片文件缺失或无法读取，请重新生成"
    return ""
