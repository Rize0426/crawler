from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.domain.contracts import ImageTextLanguage, ProductDraft
from app.pipeline import stages as pipeline_stages
from app.pipeline.retrieval_seed import resolve_retrieval_seed
from app.product_sources import ProductSourceKind, source_route_for_source


class RetrievalSeedTests(unittest.TestCase):
    def _context(
        self, root: Path,
        title: str = "3D打印风车小屋拼装模型 / 创意桌面建筑摆件",
        attributes: str = "四瓣风车造型，侧边手摇手柄，可联动风叶旋转",
    ) -> SimpleNamespace:
        seed_path = root / "seed_listing.txt"
        seed_path.write_text(
            "\n".join((
                "【建议标题｜中文】",
                title,
                "【Suggested Title | English】",
                "",
                "【搜索词建议｜中文】",
                "风车小屋 拼装模型 桌面摆件",
                "【Search Terms | English】",
                "",
            )),
            encoding="utf-8",
        )
        draft = ProductDraft()
        draft.title.value = title
        draft.listing.english_title.value = draft.title.value
        draft.form_data = {
            "title_zh": draft.title.value,
            "attributes": attributes,
        }
        draft_path = root / "product_draft.json"
        draft_path.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
        return SimpleNamespace(
            output_dir=root,
            seed_listing_path=seed_path,
            product_draft_path=draft_path,
            product_id=draft.id,
            product_source=ProductSourceKind.AMAZON,
            image_text_language=ImageTextLanguage.ZH_CN,
            seed_images=[],
            service_options=SimpleNamespace(offline=False, skip_visuals=True),
        )

    @staticmethod
    def _translation_response() -> dict:
        return {
            "id": "retrieval-translation-1",
            "choices": [{"message": {"content": json.dumps({
                "title": "3D Printed Windmill House Assembly Model Desk Decor",
                "core_phrase": "windmill house model",
                "search_terms": "3D printed windmill house model",
            })}}],
        }

    def test_amazon_route_resolves_common_chinese_category_locally_and_caches_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            route = source_route_for_source(ProductSourceKind.AMAZON)
            config = {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret",
                "AIHUB_TEXT_MODEL": "text-model",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
            ) as request:
                first = resolve_retrieval_seed(context, route, config)
                second = resolve_retrieval_seed(context, route, {})

        self.assertEqual(first["source"], "amazon")
        self.assertEqual(first["language"], "en")
        self.assertEqual(first["core_phrase"], "windmill house model")
        self.assertEqual(first["resolution_source"], "local_chinese_glossary")
        self.assertEqual(first["translation"]["strategy"], "local_category_glossary")
        self.assertEqual(second["core_phrase"], first["core_phrase"])
        request.assert_not_called()

    def test_candidate_collection_keeps_amazon_route_for_chinese_miaoshou_title(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            candidates = [
                {"id": f"ASIN-{index}", "title": f"Windmill House Model Desk Decor {index}"}
                for index in range(10)
            ]
            config = {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret",
                "AIHUB_TEXT_MODEL": "text-model",
            }
            with patch.object(
                pipeline_stages, "_run_stage",
                side_effect=lambda current, _step, handler: handler(current)[0],
            ), patch("app.config.load_dotenv", return_value=config), patch(
                "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
            ) as translation, patch(
                "app.pipeline.search.fetch_es_candidates", return_value=candidates,
            ), patch(
                "app.product_sources.amazon.cli.run_browser_collection",
            ) as browser:
                result = pipeline_stages.collect_candidates(context)

            saved = json.loads((Path(directory) / "relevant_candidates.json").read_text(encoding="utf-8"))

        self.assertEqual(result["source"], "amazon")
        self.assertEqual(result["core_phrase"], "windmill house model")
        self.assertEqual(result["combined_count"], 10)
        self.assertEqual(len(saved), 10)
        translation.assert_not_called()
        browser.assert_not_called()

    def test_common_3d_printed_products_resolve_without_model_calls(self) -> None:
        cases = (
            ("3D打印可动关节龙解压玩具", "articulated dragon toy"),
            ("3D打印机器人创意桌面摆件", "robot desk decor"),
            ("3D打印多肉植物花盆", "succulent planter"),
            ("3D打印火箭模型摆件", "rocket model"),
            ("3D打印笔筒收纳盒", "pen holder organizer"),
            ("3D打印万圣节南瓜灯", "Halloween pumpkin lamp"),
            ("3D打印游戏手柄支架", "controller stand"),
        )
        route = source_route_for_source(ProductSourceKind.AMAZON)
        with patch("app.pipeline.retrieval_seed.http_json") as request:
            for index, (title, expected) in enumerate(cases):
                with self.subTest(title=title), tempfile.TemporaryDirectory() as directory:
                    context = self._context(Path(directory), title=title, attributes="")
                    result = resolve_retrieval_seed(context, route, {})
                    self.assertEqual(result["core_phrase"], expected)
                    self.assertEqual(result["resolution_source"], "local_chinese_glossary")
                    self.assertEqual(result["translation"]["category_source"], "title")
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
