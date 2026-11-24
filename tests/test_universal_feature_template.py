import pytest

from app.generation.images import image_prompt, load_image_modules
from app.generation.crossborder import detail_canvas_contract
from app.generation.profiles import image_profile
from app.paths import IMAGE_MODULES_CONFIG, image_prompt_path


@pytest.mark.parametrize("template,language,source", [
    ("amazon-us-v1", "en", "amazon"),
    ("miaoshou-crossborder-v1", "en", "amazon"),
    ("douyin-miaoshou-v1", "zh-CN", "taobao"),
])
@pytest.mark.parametrize("product,use", [
    ("Long flat toy", "Pretend play and display"),
    ("Desktop ornament with a base", "Desktop display"),
    ("Soft fabric item", "Comfortable decoration"),
    ("Asymmetrical bent sculpture", "Decorative display"),
    ("Closed storage box", "Storage, keep the lid closed"),
    ("Small rolling mechanical toy", "Movement known, no action image evidence"),
])
def test_static_template_generalizes_geometry_and_scene_selection(template, language, source, product, use):
    module = load_image_modules(IMAGE_MODULES_CONFIG)[2]
    slot = next(slot for slot in image_profile(template, language).slots if slot.slot == module["slot"])
    platform_prompt = image_prompt_path(language, source).read_text(encoding="utf-8-sig")
    if template == "miaoshou-crossborder-v1":
        platform_prompt = platform_prompt.replace("采用 16:9 横版", "采用 1:1 正方形（1024×1024）")
    prompt = image_prompt(
        module, product, platform_prompt, language,
        detail_fact_copy=use, scene_reference_count=1, external_reference_count=0,
    )
    if template == "miaoshou-crossborder-v1":
        prompt += detail_canvas_contract(module["slot"])
        assert slot.output_size == (1024, 1024)
        assert "采用 16:9 横版" not in prompt
    elif template == "douyin-miaoshou-v1":
        assert slot.output_size[0] < slot.output_size[1]
    else:
        assert slot.output_size[0] > slot.output_size[1]
    assert "ONE large complete-product HERO and TWO contextual use/display insets" in prompt
    assert "ALL THREE views show the ENTIRE product" in prompt
    assert "主视觉与两幅情境格均完整展示整件商品" in prompt
    assert "EACH inset its OWN short complementary caption" in prompt
    assert "THIS product's known use and support surfaces" in prompt
    assert "Whole-object in-plane rotation is allowed" in prompt
    assert "不改变各部件之间的夹角、连接、相对尺寸与远近关系" in prompt
    assert "原图中不共轴的部件也保持原有夹角" in prompt
    assert "本图必须延续该主背景" in prompt
    assert "每个辅助分镜各有对应说明" in prompt
    assert "本次没有原始动作图像证据" in prompt
    for forbidden in ("魔法棒", "wand", "SAME-PRODUCT", "已认可姿态参考", "15度", "5度"):
        assert forbidden not in prompt


@pytest.mark.parametrize("template,language", [
    ("amazon-us-v1", "en"), ("miaoshou-crossborder-v1", "en"), ("douyin-miaoshou-v1", "zh-CN"),
])
def test_action_evidence_takes_priority_over_static_story_for_every_template(template, language):
    module = load_image_modules(IMAGE_MODULES_CONFIG)[2]
    prompt = image_prompt(
        module, "Moving product", "{{product_copy}}", language,
        detail_fact_copy="Press and release", action_reference_count=2,
        action_reference_facts=["Press", "Release"], scene_reference_count=1,
        external_reference_count=0,
    )
    assert image_profile(template, language).slots
    assert "按原始动作图顺序展示触发、运动方向与状态变化" in prompt
    assert "每一步原图" in prompt
    assert "仅已确认活动部位按后文限定例外" in prompt
    assert "有原始动作证据时，活动部位只按对应证据改变" in prompt
    assert "ONE large complete-product HERO" not in prompt
    assert "本次没有原始动作图像证据" not in prompt
