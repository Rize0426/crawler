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
        self.assertLess(len(prompt), 2600)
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
                self.assertIn("文字描述不能作为补画不可见孔洞、内部结构、拆解状态或未知侧背面结构的依据", prompt)

    def test_features_slot_never_uses_a_structure_diagram_as_missing_fact_fallback(self) -> None:
        """缺少动作时改用有内容的情境分镜，不生成拆解或内部示意图。"""

        module = load_image_modules(IMAGE_MODULES_CONFIG)[2]
        prompt = image_prompt(module, "商品信息：", "{{product_copy}}", "en")
        self.assertIn("没有动作依据时用同一主环境中的不同实物搭配与情境分镜", prompt)
        self.assertIn("不把同一张图拆成部位裁切", prompt)
        self.assertIn("文字提到可拆装也不能据此补画拆解状态", prompt)
        self.assertNotIn("使用分层、分部标注或正交结构关系图", prompt)
        self.assertNotIn("结构替代版", prompt)

    def test_empty_plans_keep_captions_and_allow_relevant_natural_copy(self) -> None:
        modules = load_image_modules(IMAGE_MODULES_CONFIG)
        plan = {"mode": "verified_source_excerpts", "slots": {
            "02_detail_closeup": [], "03_features_function": [],
        }}
        for language in ("zh-CN", "en"):
            detail = image_prompt(
                modules[1], "Star wand", "{{product_copy}}", language,
                detail_fact_copy="Rounded star head and segmented grip.", detail_content_plan=plan,
            )
            self.assertIn("Rounded star head and segmented grip.", detail)
            self.assertIn("局部特写镜头框和简短描述", detail)
            self.assertIn("不得推断材质、工艺、隐藏结构、性能", detail)
            self.assertNotIn("没有已选标签时不从标题", detail)
            usage = image_prompt(
                modules[2], "Star wand", "{{product_copy}}", language,
                detail_fact_copy="For pretend play and display.", detail_content_plan=plan,
            )
            self.assertIn("For pretend play and display.", usage)
            self.assertIn("每个分镜各有对应说明", usage)
            self.assertIn("缺少图像依据时保持原姿态", usage)
            self.assertIn("一幅大幅完整商品主视觉加两幅有不同主题的辅助情境分镜", usage)
            self.assertIn("每个辅助分镜都要有对应的简短文字", usage)
            self.assertIn("不要求连续摘录原文", usage)
            self.assertIn("舒适、美观等适度主观描述", usage)
            self.assertNotIn("镜头数量不等于标签数量", usage)
            self.assertNotIn("只有一条已确认用途时只展示这一条", usage)

    def test_verified_fact_anchors_do_not_lock_final_captions_or_panel_count(self) -> None:
        plan = {"mode": "verified_source_excerpts", "slots": {
            "02_detail_closeup": [{"label": "分段握柄", "kind": "visible_detail"}],
            "03_features_function": [{"label": "角色扮演", "kind": "usage"}],
        }}
        for language in ("zh-CN", "en"):
            for module in load_image_modules(IMAGE_MODULES_CONFIG)[1:3]:
                with self.subTest(language=language, slot=module["slot"]):
                    prompt = image_prompt(module, "Star wand", "{{product_copy}}", language,
                                          detail_content_plan=plan)
                    self.assertIn("事实锚点，非逐字上图稿", prompt)
                    self.assertIn("可自然改写、翻译", prompt)
                    self.assertIn("舒适、美观等适度主观描述", prompt)
                    self.assertIn("一个锚点可以支持多个不同主题的分镜说明", prompt)
                    self.assertNotIn("只把 label 作为可见文字", prompt)
                    self.assertNotIn("不能改写已确定的标签", prompt)
                    self.assertNotIn("无依据的舒适", prompt)
                    self.assertNotIn("labels exactly", prompt)

    def test_static_storyboard_uses_distinct_scenes_with_individual_captions(self) -> None:
        prompt = image_prompt(
            load_image_modules(IMAGE_MODULES_CONFIG)[2], "Star wand", "{{product_copy}}", "en",
            scene_reference_count=1,
        )
        self.assertIn("Both insets must be contextual product scenes", prompt)
        self.assertIn("ALL THREE views show the ENTIRE product", prompt)
        self.assertIn("主视觉与两幅情境格均完整展示整件商品", prompt)
        self.assertIn("EACH inset its OWN short complementary caption", prompt)
        self.assertIn("ONE large complete-product HERO", prompt)
        self.assertIn("delicate theme-matched frames", prompt)
        self.assertIn("不要仅靠散景光斑", prompt)
        self.assertIn("主背景仍延续套图", prompt)
        self.assertNotIn("plus two distinctly framed close-up insets", prompt)
        self.assertNotIn("TWO clearly bounded close-up insets", prompt)

    def test_approved_story_composition_is_shared_across_template_canvases(self) -> None:
        from app.generation.profiles import image_profile

        for template, language in (("amazon-us-v1", "en"), ("miaoshou-crossborder-v1", "en"),
                                   ("douyin-miaoshou-v1", "zh-CN")):
            with self.subTest(template=template):
                profile = image_profile(template, language)
                self.assertIn("03_features_function", [item.slot for item in profile.slots])
                prompt = image_prompt(load_image_modules(IMAGE_MODULES_CONFIG)[2], "Wand", "{{product_copy}}", language)
                self.assertIn("ONE large complete-product HERO and TWO contextual use/display insets", prompt)
                self.assertIn("保持本模板画幅", prompt)
                self.assertIn("主镜头保留01环境", prompt)
                self.assertIn("UNIVERSAL COMPOSITION", prompt)

    def test_displays_allow_whole_object_placement_but_preserve_internal_geometry(self) -> None:
        for module in load_image_modules(IMAGE_MODULES_CONFIG)[:3]:
            with self.subTest(slot=module["slot"]):
                prompt = image_prompt(module, "Toy", "{{product_copy}}")
                self.assertIn("锁定原图可见投影，不重新推演3D机位", prompt)
                self.assertIn("商品可作为完整整体平移、等比缩放", prompt)
                self.assertIn("不改变各部件之间的夹角、连接、相对尺寸与远近关系", prompt)
                self.assertIn("原图中不共轴的部件也保持原有夹角", prompt)
                self.assertIn("不强制所有商品直立", prompt)
                self.assertNotIn("魔法棒", prompt)
                self.assertNotIn("15度", prompt)
                self.assertNotIn("5度", prompt)
                self.assertNotIn("0至8度", prompt)
                self.assertIn("不是改变关节、开合、连接或玩法状态", prompt)
                self.assertIn("图像依据不足时沿用原视角", prompt)
                self.assertIn("前景或中景清晰可见", prompt)
                self.assertIn("不把布景做成套装清单、附赠物、新部件", prompt)
                self.assertIn("不凭主题添加发光、声音、投射或自动运动", prompt)
        dimension = image_prompt(
            load_image_modules(IMAGE_MODULES_CONFIG)[3], "Toy", "{{product_copy}}",
            scene_reference_count=1,
        )
        self.assertNotIn("【可信机位与实物布景】", dimension)
        self.assertIn("商品保持原视角，不新增道具或其他视图", dimension)
        self.assertIn("厚度仅在规格文字区列出数值和单位", dimension)
        self.assertNotIn("【可信机位与实物布景】", dimension)

    def test_static_storyboard_preserves_projection_without_product_specific_reference(self) -> None:
        prompt = image_prompt(
            load_image_modules(IMAGE_MODULES_CONFIG)[2], "Product", "{{product_copy}}", "en",
            scene_reference_count=1, external_reference_count=0,
        )
        self.assertIn("UNIVERSAL COMPOSITION", prompt)
        self.assertIn("Whole-object in-plane rotation is allowed", prompt)
        self.assertIn("NEVER rotate individual parts or invent a new 3D view", prompt)
        self.assertIn("including parts that are not coaxial in the source", prompt)
        self.assertIn("THIS product's known use and support surfaces", prompt)
        self.assertNotIn("魔法棒", prompt)
        self.assertNotIn("wand", prompt.lower())
        self.assertNotIn("已认可姿态参考", prompt)
        self.assertNotIn("5 degrees", prompt)
        self.assertNotIn("15 degrees", prompt)
        self.assertNotIn("0-8 degrees", prompt)

    def test_scene_reference_and_action_references_have_distinct_numbered_roles(self) -> None:
        module = load_image_modules(IMAGE_MODULES_CONFIG)[2]
        prompt = image_prompt(
            module, "Press toy", "{{product_copy}}", external_reference_count=2,
            scene_reference_count=1, action_reference_count=1,
            action_reference_facts=["Press", "Release"],
        )
        self.assertIn("@图片4 是同一商品已完成的01场景图", prompt)
        self.assertIn("@图片5 起的 1 张", prompt)
        self.assertIn("每一步原图", prompt)
        self.assertIn("不是动作或尺寸证据", prompt)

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
