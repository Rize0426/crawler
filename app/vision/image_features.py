"""用于 Top1 视觉候选比较的轻量、可审计图片特征。"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

from PIL import Image, ImageOps


FEATURE_VERSION = "top1-image-features-v1"
NORMALIZED_SIZE = (64, 64)
MIN_IMAGE_SIDE = 16
MAX_IMAGE_SIDE = 12_000
MAX_IMAGE_PIXELS = 80_000_000
_HASH_BITS = 64
_HISTOGRAM_BINS = 16
_LAYOUT_SIZE = (8, 8)


@dataclass(frozen=True)
class ImageFeatures:
    """保存版本化特征及原始尺寸，避免调用方依赖图片来源。"""

    version: str
    original_width: int
    original_height: int
    difference_hash: int
    color_histogram: tuple[float, ...]
    luminance_layout: tuple[float, ...]


def normalize_image(image: Image.Image) -> Image.Image:
    """校正 EXIF 朝向、透明背景并归一化为固定尺寸 RGB 图片。"""

    if not isinstance(image, Image.Image):
        raise TypeError("image 必须是 PIL.Image.Image")
    width, height = image.size
    _validate_dimensions(width, height)

    oriented = ImageOps.exif_transpose(image)
    if oriented.mode in {"RGBA", "LA"} or "transparency" in oriented.info:
        rgba = oriented.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        oriented = Image.alpha_composite(background, rgba).convert("RGB")
    else:
        oriented = oriented.convert("RGB")

    resized = ImageOps.contain(oriented, NORMALIZED_SIZE, method=Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", NORMALIZED_SIZE, (255, 255, 255))
    offset = ((NORMALIZED_SIZE[0] - resized.width) // 2, (NORMALIZED_SIZE[1] - resized.height) // 2)
    canvas.paste(resized, offset)
    return canvas


def extract_image_features(image: Image.Image) -> ImageFeatures:
    """从 Pillow 图片提取稳定的感知哈希、颜色直方图和亮度布局。"""

    width, height = image.size
    _validate_dimensions(width, height)
    normalized = normalize_image(image)

    # 差分哈希对轻微缩放和压缩较稳定，颜色统计补充同色系线索。
    gray_hash = normalized.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    hash_pixels = list(gray_hash.getdata())
    difference_hash = 0
    for row in range(8):
        row_start = row * 9
        for column in range(8):
            difference_hash = (difference_hash << 1) | int(
                hash_pixels[row_start + column] > hash_pixels[row_start + column + 1]
            )

    histogram = [0.0] * (_HISTOGRAM_BINS * 3)
    for red, green, blue in normalized.getdata():
        histogram[red * _HISTOGRAM_BINS // 256] += 1.0
        histogram[_HISTOGRAM_BINS + green * _HISTOGRAM_BINS // 256] += 1.0
        histogram[2 * _HISTOGRAM_BINS + blue * _HISTOGRAM_BINS // 256] += 1.0
    pixel_count = NORMALIZED_SIZE[0] * NORMALIZED_SIZE[1]
    color_histogram = tuple(value / pixel_count for value in histogram)

    layout = normalized.convert("L").resize(_LAYOUT_SIZE, Image.Resampling.LANCZOS)
    luminance_layout = tuple(value / 255.0 for value in layout.getdata())
    return ImageFeatures(
        version=FEATURE_VERSION,
        original_width=width,
        original_height=height,
        difference_hash=difference_hash,
        color_histogram=color_histogram,
        luminance_layout=luminance_layout,
    )


def pairwise_similarity(left: ImageFeatures, right: ImageFeatures) -> float:
    """计算两张图的 0 到 1 轻量视觉相似度。"""

    _validate_features(left)
    _validate_features(right)
    if left == right:
        return 1.0
    hash_score = 1.0 - (left.difference_hash ^ right.difference_hash).bit_count() / _HASH_BITS
    histogram_score = sum(
        min(left_value, right_value)
        for left_value, right_value in zip(left.color_histogram, right.color_histogram)
    ) / 3.0
    layout_score = 1.0 - sum(
        abs(left_value - right_value)
        for left_value, right_value in zip(left.luminance_layout, right.luminance_layout)
    ) / len(left.luminance_layout)
    return _clamp01(0.60 * hash_score + 0.30 * histogram_score + 0.10 * layout_score)


def aggregate_pairwise_scores(scores: Sequence[float], top_k: int = 3) -> dict[str, float | int]:
    """以最高配对分和最高 K 项均值等权汇总匹配证据。"""

    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
        raise ValueError("top_k 必须是正整数")
    values = [float(score) for score in scores]
    if not values:
        raise ValueError("至少需要一个配对分数")
    if any(not math.isfinite(score) or score < 0.0 or score > 1.0 for score in values):
        raise ValueError("配对分数必须是 0 到 1 之间的有限数值")

    ordered = sorted(values, reverse=True)
    selected = ordered[:top_k]
    maximum = ordered[0]
    top_k_mean = sum(selected) / len(selected)
    return {
        "score": (maximum + top_k_mean) / 2.0,
        "max_score": maximum,
        "top_k_mean": top_k_mean,
        "top_k": len(selected),
        "pair_count": len(ordered),
    }


def compare_image_sets(
    input_images: Sequence[ImageFeatures],
    candidate_images: Sequence[ImageFeatures],
    top_k: int = 3,
) -> dict[str, float | int]:
    """全量比较输入图与候选图，并按最高分和 Top-K 均值汇总。"""

    if not input_images or not candidate_images:
        raise ValueError("输入图和候选图都必须至少包含一张有效图片")
    scores = [pairwise_similarity(source, candidate) for source in input_images for candidate in candidate_images]
    return aggregate_pairwise_scores(scores, top_k=top_k)


def _validate_dimensions(width: int, height: int) -> None:
    """拒绝过小、异常长宽或超大像素面积的输入，避免无效特征和过量分配。"""

    if width < MIN_IMAGE_SIDE or height < MIN_IMAGE_SIDE:
        raise ValueError(f"图片边长不足 {MIN_IMAGE_SIDE} 像素：{width}x{height}")
    if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS:
        raise ValueError(f"图片尺寸超出处理限制：{width}x{height}")


def _validate_features(features: ImageFeatures) -> None:
    """确认特征版本和向量形状兼容后再进行数值运算。"""

    if features.version != FEATURE_VERSION:
        raise ValueError(f"不兼容的图片特征版本：{features.version}")
    if not (0 <= features.difference_hash < (1 << _HASH_BITS)):
        raise ValueError("差分哈希超出有效范围")
    if len(features.color_histogram) != _HISTOGRAM_BINS * 3:
        raise ValueError("颜色直方图长度不匹配")
    if len(features.luminance_layout) != _LAYOUT_SIZE[0] * _LAYOUT_SIZE[1]:
        raise ValueError("亮度布局长度不匹配")
    values = (*features.color_histogram, *features.luminance_layout)
    if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in values):
        raise ValueError("图片特征包含无效数值")


def _clamp01(value: float) -> float:
    """抵消浮点误差，保证对外相似度严格落在闭区间 [0, 1]。"""

    return max(0.0, min(1.0, value))
