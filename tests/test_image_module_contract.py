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

    def test_slot_contract_is_compact_and_appears_once_after_platform_template(self) -> None:
        """单次末尾合同覆盖平台建议，避免重复展开稀释模块重点。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[1]
        prompt = image_prompt(
            module,
            "商品标题：测试商品\n商品名称：测试\n商品信息：",
            "平台模板开始\n{{product_copy}}\n平台模板结束",
            "zh-CN",
        )
        self.assertGreater(prompt.index("【最高优先级：本槽位任务合同】"), prompt.index("平台模板结束"))
        self.assertEqual(prompt.count("【最高优先级：本槽位任务合同】"), 1)
        self.assertEqual(prompt.count(module["objective"]), 1)
        self.assertLess(len(prompt), 1800)
        self.assertIn("本槽位唯一任务", prompt)
        self.assertIn("不得猜测或编造数字、单位、功效、性能", prompt)

    def test_missing_fact_fallback_never_allows_quantified_claims(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        prompt = image_prompt(module, "商品标题：无规格商品", "{{product_copy}}", "zh-CN")
        self.assertIn("未知规格不估算", prompt)
        self.assertIn("字段缺失直接省略，不生成占位数字", prompt)
        self.assertIn("不得猜测或编造数字、单位", prompt)

    def test_all_slots_keep_visible_geometry_and_assembly_state(self) -> None:
        """有文字卖点也不能推演用户商品图未展示的结构。"""

        for module in load_image_modules(IMAGE_MODULES_CONFIG):
            with self.subTest(slot=module["slot"]):
                prompt = image_prompt(module, "商品信息：可拆装商品", "{{product_copy}}", "zh-CN")
                self.assertIn("保持商品图原有外形、比例、颜色、连接与组装状态", prompt)
                self.assertIn("文字描述不能作为补画不可见孔洞、内部结构、拆解状态或新视角的依据", prompt)

    def test_features_slot_never_uses_a_structure_diagram_as_missing_fact_fallback(self) -> None:
        """缺少卖点时退回完整展示，不生成拆解或内部示意图。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[2]
        prompt = image_prompt(module, "商品信息：", "{{product_copy}}", "en")
        self.assertIn("没有卖点事实时只展示完整商品，省略功能标签", prompt)
        self.assertIn("文字提到可拆装也不能据此补画拆解状态", prompt)
        self.assertNotIn("使用分层、分部标注或正交结构关系图", prompt)
        self.assertNotIn("结构替代版", prompt)

    def test_dimensions_slot_does_not_turn_product_colors_into_options(self) -> None:
        """四色构成和颜色名称只描述当前商品，不得渲染为颜色选择。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        product_copy = (
            "Product title: Multi-Color Product\n"
            "Product information: Blue, purple and yellow regions form the current product's "
            "color-blocked finish."
        )
        prompt = image_prompt(
            module,
            product_copy,
            "{{product_copy}}",
            "en",
            component_colors=["Blue", "purple", "yellow"],
            sku_count=1,
        )
        self.assertIn(product_copy, prompt)
        self.assertIn("当前商品仅有一个 SKU", prompt)
        self.assertIn("不得转换为颜色选项", prompt)
        self.assertGreater(prompt.index("【最高优先级：本槽位任务合同】"), prompt.index(product_copy))

    def test_dimensions_slot_allows_explicit_available_color_choices(self) -> None:
        """商品信息明确表达下单选择时，可按原文展示真实颜色变体。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        product_copy = (
            "Product information: Available colors: Black and White. "
            "Customers choose one of these two color variants when ordering."
        )
        prompt = image_prompt(module, product_copy, "{{product_copy}}", "en")

        self.assertIn(product_copy, prompt)
        self.assertIn("只有明确对应真实 SKU 的颜色变体才可列为选项", prompt)
        self.assertNotIn("当前商品仅有一个 SKU", prompt)
        self.assertGreater(prompt.index("【最高优先级：本槽位任务合同】"), prompt.index("Available colors"))

    def test_dimensions_records_keep_axes_values_units_and_qualifiers(self) -> None:
        """完整量测记录不受卖点标签字数限制，方向不明时不能猜轴向。"""

        modules = load_image_modules(IMAGE_MODULES_CONFIG)
        specification_copy = "Length: approximately 92 mm\nWidth: 61 mm\nMaximum height including base: 145 mm"
        for language in ("zh-CN", "en"):
            with self.subTest(language=language):
                prompt = image_prompt(
                    modules[3], "商品标题：测试商品", "{{product_copy}}", language,
                    specification_copy=specification_copy,
                )
                self.assertIn(specification_copy, prompt)
                self.assertIn("先完整展示所有明确尺寸及单位", prompt)
                self.assertIn("不得只写长宽高名称或画无数字箭头", prompt)
                self.assertIn("方向不明时保留原文尺寸组合，不猜轴向", prompt)
                self.assertIn("表单尺寸始终标注为商品尺寸", prompt)
                if language == "en":
                    self.assertIn("records are exempt from label length and count limits", prompt)
                else:
                    self.assertIn("尺寸与规格记录不受短标签字数和数量上限", prompt)
        for module in modules[:3]:
            prompt = image_prompt(module, "测试商品", "{{product_copy}}", specification_copy=specification_copy)
            self.assertNotIn(specification_copy, prompt)

    def test_lifestyle_prompt_has_no_advertising_text_policy(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[0]
        prompt = image_prompt(
            module, "商品标题：桌面风车模型\n商品特点：手摇旋转",
            "商品事实：{{product_copy}}",
            "zh-CN", external_reference_count=0,
        )
        self.assertIn("画面不添加文案", prompt)
        self.assertIn("忽略模板中借鉴外部参考图的要求", prompt)
        self.assertNotIn("@图片2 至 @图片1", prompt)
        self.assertNotIn("标题最多 1 条", prompt)

    def test_dimensions_prompt_uses_fixed_heading_without_product_title(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        prompt = image_prompt(
            module, "商品标题：桌面风车模型", "{{product_copy}}", "zh-CN",
            specification_copy="高度：145 mm",
        )
        self.assertIn("最上方唯一栏目标题为“尺寸与规格”", prompt)
        self.assertNotIn("标题最多 1 条", prompt)
        self.assertIn("不展示商品标题", prompt)
        self.assertIn("高度：145 mm", prompt)

    def test_english_dimensions_prompt_has_fixed_top_heading(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[3]
        prompt = image_prompt(module, "Product title: Desk fan", "{{product_copy}}", "en")
        self.assertIn('最上方唯一栏目标题为“Dimensions & Specifications”', prompt)
        self.assertEqual(prompt.count("Dimensions & Specifications"), 1)
        self.assertNotIn("{{specification_heading}}", prompt)
        self.assertNotIn("Use at most one headline", prompt)


if __name__ == "__main__":
    unittest.main()
