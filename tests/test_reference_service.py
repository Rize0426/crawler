"""验证批次和单图复用 Top10 候选池及最终参考图来源审计。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.vision import reference_service


class ReferenceServiceTests(unittest.TestCase):
    """覆盖 Top10 候选池、商品图门槛和 Top1 审计的一致性。"""

    def test_only_top_ten_are_available_and_style_images_are_not_product_images(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            external = output / "external.jpg"
            style = root / "style.jpg"
            Image.new("RGB", (64, 64), "blue").save(external)
            Image.new("RGB", (64, 64), "red").save(style)
            candidates = [
                {"id": f"ITEM-{index}", "title": f"Model item {index}", "image_urls": [f"https://example.test/{index}.jpg"],
                 "_retrieval_score": 1.0 - index / 100}
                for index in range(20)
            ]
            candidate_file = output / "reference_candidate_pool.json"
            candidate_file.write_text(json.dumps(candidates), encoding="utf-8")

            def fake_download(raw_top, _destination, **_kwargs):
                candidate_pool = raw_top["_reference_candidate_pool"]
                self.assertEqual(len(candidate_pool), 10)
                self.assertEqual(
                    [item["id"] for item in candidate_pool],
                    [f"ITEM-{index}" for index in range(10)],
                )
                raw_top["_reference_selected_images"] = [{
                    "file": str(external.resolve()), "url": "https://example.test/0.jpg",
                    "candidate_id": "ITEM-0", "candidate_title": "Model item 0",
                }]
                raw_top["_reference_composite_score"] = 0.91
                raw_top["_reference_visual_score"] = {"score": 0.8}
                return [external]

            with patch.object(reference_service, "download_reference_candidates", side_effect=fake_download), patch.object(
                reference_service, "select_generation_references", return_value={"selected_indices": [1]},
            ):
                selected = reference_service.ensure_generation_references(
                    explicit_paths=[style], candidate_file=candidate_file, destination=output,
                    config={}, input_images=[],
                )

            self.assertEqual(selected, [style, external])
            selection = json.loads((output / "reference_selection.json").read_text(encoding="utf-8"))
            self.assertEqual(selection["external_product_reference_count"], 1)
            self.assertEqual(selection["selected_sources"][0]["source"], "explicit_style_reference")
            self.assertEqual(selection["selected_sources"][1]["candidate_id"], "ITEM-0")
            top1 = json.loads((output / "top1.json").read_text(encoding="utf-8"))
            self.assertEqual(top1["asin"], "ITEM-0")
            self.assertEqual(top1["source"], "amazon")
            self.assertEqual(top1["reference_composite_score"], 0.91)
            self.assertEqual(top1["valid_reference_image_count"], 1)
            self.assertEqual(len(top1["reference_selected_images"]), 1)

    def test_batch_reference_download_uses_shared_semantic_top1_selection(self) -> None:
        """批次生图必须在完整候选池中执行与单图相同的语义 Top1 决选。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            input_image = root / "input.jpg"
            external = root / "external.jpg"
            Image.new("RGB", (64, 64), "yellow").save(input_image)
            Image.new("RGB", (64, 64), "blue").save(external)
            first = {"id": "ROBOT", "title": "Robot", "image_urls": ["https://example.test/robot.jpg"]}
            second = {"id": "MATCH", "title": "Cam Slider", "image_urls": ["https://example.test/match.jpg"]}
            candidate_file = output / "reference_candidate_pool.json"
            candidate_file.write_text(json.dumps([first, second]), encoding="utf-8")

            selected_top = {
                **second,
                "_reference_composite_score": 0.88,
                "_reference_semantic_review": {"same_product_type": True, "semantic_score": 0.9},
                "_top1_selection_mode": "thumbnail_semantic_70_retrieval_20_visual_10",
            }

            def fake_download(raw_top, _destination, **_kwargs):
                self.assertEqual(raw_top["id"], "MATCH")
                self.assertEqual(
                    [item["id"] for item in raw_top["_reference_candidate_pool"]],
                    ["MATCH", "ROBOT"],
                )
                raw_top["_reference_selected_images"] = [{
                    "file": str(external.resolve()), "url": "https://example.test/match.jpg",
                    "candidate_id": "MATCH", "candidate_title": "Cam Slider",
                }]
                return [external]

            with patch.object(
                reference_service, "select_top_candidate_by_thumbnail", return_value=selected_top,
            ) as selector, patch.object(
                reference_service, "download_reference_candidates", side_effect=fake_download,
            ), patch.object(
                reference_service, "select_generation_references", return_value={"selected_indices": [1]},
            ):
                selected = reference_service.ensure_generation_references(
                    explicit_paths=[], candidate_file=candidate_file, destination=output,
                    config={
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "test-key",
                    },
                    input_images=[input_image],
                )
                cached = reference_service.ensure_generation_references(
                    explicit_paths=[], candidate_file=candidate_file, destination=output,
                    config={
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "test-key",
                    },
                    input_images=[input_image],
                )

            top1 = json.loads((output / "top1.json").read_text(encoding="utf-8"))

        self.assertEqual(selected, [external])
        self.assertEqual([path.resolve() for path in cached], [external.resolve()])
        selector.assert_called_once()
        self.assertIsNotNone(selector.call_args.kwargs["semantic_reviewer"])
        self.assertEqual(top1["asin"], "MATCH")
        self.assertEqual(top1["reference_semantic_review"]["semantic_score"], 0.9)


if __name__ == "__main__":
    unittest.main()
