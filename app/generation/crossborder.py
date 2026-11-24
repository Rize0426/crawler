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


def detail_canvas_contract(slot: str) -> str:
    """Keep the square canvas policy subordinate to each detail slot's content."""
    if slot not in SLOTS[2:]:
        raise ValueError(f"Unsupported cross-border detail slot: {slot}")
    content_policy = (
        "Dimension annotations belong in this slot only; use supplied measurements and units, never estimates. "
        if slot == "04_dimensions_specs" else
        "Do not add product measurements, size labels, dimension arrows, rulers or specification tables. "
        "Do not copy them from product text or reference images. "
    )
    text_policy = (
        "All visible text must be English. Natural panel-specific descriptions, including moderate subjective "
        "comfort or appearance wording, are allowed; exact source quotations are not required. "
        "Do not invent actions, physical capabilities, materials, included accessories or durability claims. "
        if slot in {"02_detail_closeup", "03_features_function"} else
        "Any visible text authorized by this slot must be English and factual. "
    )
    return (
        "\nCanvas contract: create one square 1:1 image at 1024x1024. "
        "Arrange the product and only the content authorized by this slot inside the square "
        "with clear margins; no cropping or portrait/landscape composition. "
        "Canvas pixel dimensions are output settings, never visible product measurements. "
        + content_policy
        + text_policy
        + "No medical, therapeutic, safety, environmental, certification, trademark, "
        "discount or guaranteed-result claims.\n"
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
