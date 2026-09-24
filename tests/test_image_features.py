"""验证 Top1 共享轻量视觉特征的规范化、比较和输入边界。"""

from __future__ import annotations

from dataclasses import replace
import unittest

from PIL import Image

from app.vision.image_features import (
    FEATURE_VERSION,
    aggregate_pairwise_scores,
    compare_image_sets,
    extract_image_features,
    normalize_image,
    pairwise_similarity,
)


class ImageFeaturesTests(unittest.TestCase):
    """覆盖图像解码后的特征生成与相似度汇总契约。"""

    def test_normalization_applies_exif_orientation_and_white_alpha(self) -> None:
        image = Image.new("RGBA", (40, 20), (220, 10, 20, 255))
        image.putpixel((0, 0), (0, 0, 0, 0))
        image.getexif()[274] = 6

        normalized = normalize_image(image)

        self.assertEqual(normalized.size, (64, 64))
        self.assertEqual(normalized.mode, "RGB")
        self.assertEqual(normalized.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(normalized.getpixel((32, 32)), (220, 10, 20))

    def test_same_image_scores_one_and_features_are_versioned(self) -> None:
        image = Image.new("RGB", (160, 120), (45, 110, 180))

        features = extract_image_features(image)

        self.assertEqual(features.version, FEATURE_VERSION)
        self.assertEqual(features.original_width, 160)
        self.assertEqual(features.original_height, 120)
        self.assertEqual(pairwise_similarity(features, features), 1.0)

    def test_pair_scores_use_maximum_and_top_k_mean(self) -> None:
        result = aggregate_pairwise_scores([0.1, 0.9, 0.8], top_k=2)

        self.assertEqual(result["max_score"], 0.9)
        self.assertAlmostEqual(result["top_k_mean"], 0.85)
        self.assertAlmostEqual(result["score"], 0.875)
        self.assertEqual(result["pair_count"], 3)

    def test_set_comparison_scores_every_input_candidate_pair(self) -> None:
        first = extract_image_features(Image.new("RGB", (80, 80), "white"))
        second = extract_image_features(Image.new("RGB", (80, 80), "black"))

        result = compare_image_sets([first, second], [first, second], top_k=3)

        self.assertEqual(result["pair_count"], 4)
        self.assertEqual(result["max_score"], 1.0)
        self.assertGreater(result["top_k_mean"], 0.5)

    def test_dimensions_empty_inputs_and_feature_versions_are_validated(self) -> None:
        with self.assertRaises(ValueError):
            extract_image_features(Image.new("RGB", (15, 30)))
        with self.assertRaises(ValueError):
            compare_image_sets([], [], top_k=1)
        with self.assertRaises(ValueError):
            aggregate_pairwise_scores([0.5], top_k=0)

        feature = extract_image_features(Image.new("RGB", (32, 32), "gray"))
        incompatible = replace(feature, version="old-features")
        with self.assertRaises(ValueError):
            pairwise_similarity(feature, incompatible)


if __name__ == "__main__":
    unittest.main()
