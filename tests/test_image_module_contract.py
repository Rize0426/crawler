from __future__ import annotations

import unittest

from app.generation.images import image_prompt, load_image_modules
from app.paths import IMAGE_MODULES_CONFIG


class ImageModuleContractTests(unittest.TestCase):
    def test_every_detail_slot_has_an_explicit_contract(self) -> None:
        modules = load_image_modules(IMAGE_MODULES_CONFIG)
        self.assertEqual([module["slot"] for module in modules], [
            "01_lifestyle_atmosphere",
            "02_detail_closeup",
            "03_features_function",
            "04_dimensions_specs",
        ])
        required = {
            "objective", "consumer_question", "layout", "camera",
            "facts_required", "fallback", "forbidden_elements",
        }
        for module in modules:
            self.assertTrue(required.issubset(module))
            self.assertTrue(module["facts_required"])
            self.assertTrue(module["forbidden_elements"])

    def test_slot_contract_is_high_priority_and_repeated_after_platform_template(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[1]
        prompt = image_prompt(
            module,
            "商品标题：测试商品\n商品名称：测试\n商品信息：",
            "平台模板开始\n{{product_copy}}\n平台模板结束",
            "zh-CN",
        )
        self.assertLess(prompt.index("【最高优先级：本槽位任务合同】"), prompt.index("平台模板开始"))
        self.assertGreater(prompt.index("【最终执行覆盖：只执行当前槽位】"), prompt.index("平台模板结束"))
        self.assertIn("本槽位唯一任务", prompt)
        self.assertIn("不得猜测或编造数字、单位、功效、性能", prompt)

    def test_missing_fact_fallback_never_allows_quantified_claims(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        prompt = image_prompt(module, "商品标题：无规格商品", "{{product_copy}}", "zh-CN")
        self.assertIn("未知规格不估算", prompt)
        self.assertIn("不生成占位数字或事实标签", prompt)
        self.assertIn("不得猜测或编造数字、单位", prompt)

    def test_dimensions_slot_does_not_invent_unseen_product_views_or_parts(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        prompt = image_prompt(module, "商品标题：三脚商品", "{{product_copy}}", "zh-CN")
        self.assertIn("锁定输入商品图的原有视角", prompt)
        self.assertIn("不生成正视、侧视、顶视、背视或其他输入图中未显示的视角", prompt)
        self.assertIn("不得增减、遮挡或重排支脚", prompt)
        self.assertIn("不得生成或使用商品的其他视角图", prompt)

    def test_dimensions_slot_does_not_turn_product_colors_into_options(self) -> None:
        """四色构成和颜色名称只描述当前商品，不得渲染为颜色选择。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        product_copy = (
            "Product title: Stardust Star Wand\n"
            "Product information: Four-Color Style: Midnight blue, lavender purple, sky blue and "
            "sunflower yellow create a bright color-blocked finish, with four color regions designed "
            "for multi-color 3D printing."
        )
        prompt = image_prompt(
            module,
            product_copy,
            "{{product_copy}}",
            "en",
        )
        self.assertIn(product_copy, prompt)
        self.assertIn("判断依据是完整选择语义，不以是否出现某个固定关键词为充分条件", prompt)
        self.assertIn("four-color、multicolor、color regions、color-blocked", prompt)
        self.assertIn("不得拆成色卡、颜色图例、颜色名称列表或可选颜色", prompt)
        self.assertIn("不代表存在其他可选颜色", prompt)
        self.assertGreater(
            prompt.rindex("以下元素绝对禁止出现："),
            prompt.index("Four-Color Style"),
        )

    def test_dimensions_slot_allows_explicit_available_color_choices(self) -> None:
        """商品信息明确表达下单选择时，可按原文展示真实颜色变体。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        product_copy = (
            "Product information: Available colors: Black and White. "
            "Customers choose one of these two color variants when ordering."
        )
        prompt = image_prompt(module, product_copy, "{{product_copy}}", "en")

        self.assertIn(product_copy, prompt)
        self.assertIn("可供消费者选择、下单或对应真实 SKU 的多个颜色款式", prompt)
        self.assertIn("才可按原文展示相应颜色选项", prompt)
        self.assertIn("只有商品信息完整语义明确说明消费者可选择、下单或存在真实颜色 SKU 时才允许按原文展示", prompt)
        self.assertGreater(
            prompt.rindex("以下元素绝对禁止出现："),
            prompt.index("Available colors"),
        )


if __name__ == "__main__":
    unittest.main()
