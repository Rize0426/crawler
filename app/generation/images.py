"""构建生图提示词，并路由支持参考图的图片生成请求。"""

from __future__ import annotations

import base64
import json
import math
import time
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps

from app.domain.contracts import ImageTextLanguage
from app.http_client import HttpRequestError, http_json, http_multipart_json
from app.product_sources.contracts import ProductSourceKind

OUTPUT_SIZE = (1536, 864)
REQUEST_SIZE = "1536x864"
PROMPT_PLACEHOLDERS = ("{{product_copy}}",)
PRODUCT_MAIN_PLAIN_SLOT = "00_product_main_plain"
PRODUCT_MAIN_TEXT_SLOT = "00_product_main_text"
PRODUCT_MAIN_SLOTS = (PRODUCT_MAIN_PLAIN_SLOT, PRODUCT_MAIN_TEXT_SLOT)
PRODUCT_MAIN_OUTPUT_SIZE = (480, 480)
PRODUCT_MAIN_REQUEST_SIZE = "1024x1024"
PRODUCT_MAIN_MAX_BYTES = 3 * 1024 * 1024
ZH_DETAIL_OUTPUT_SIZE = (960, 1280)
ZH_DETAIL_REQUEST_SIZE = "1024x1536"
DETAIL_MAX_BYTES = 3 * 1024 * 1024
IMAGE_TRANSIENT_RETRY_MAX_DELAY = 60.0
IMAGE_EDIT_TIMEOUT_SECONDS = 300


IMAGE_MODULE_FIELDS = (
    "objective",
    "consumer_question",
    "layout",
    "camera",
    "facts_required",
    "fallback",
    "forbidden_elements",
)


def load_image_modules(path: Path) -> list[dict[str, Any]]:
    """从配置文件加载图片槽位，避免在流程代码中写死商品或模块提示。"""

    value = json.loads(path.read_text(encoding="utf-8-sig"))
    modules = value.get("modules") if isinstance(value, dict) else None
    if not isinstance(modules, list) or not modules:
        raise ValueError(f"Image module configuration must contain a non-empty modules list: {path}")
    normalized: list[dict[str, Any]] = []
    slots: set[str] = set()
    for index, item in enumerate(modules, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Image module {index} must be an object: {path}")
        slot = str(item.get("slot") or "").strip()
        brief = str(item.get("brief") or "").strip()
        if not slot or not brief:
            raise ValueError(f"Image module {index} requires slot and brief: {path}")
        for field in IMAGE_MODULE_FIELDS:
            value = item.get(field)
            if field in {"facts_required", "forbidden_elements"}:
                if not isinstance(value, list) or not all(str(entry).strip() for entry in value):
                    raise ValueError(f"Image module {index} requires a non-empty {field} list: {path}")
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f"Image module {index} requires {field}: {path}")
        if slot in slots:
            raise ValueError(f"Duplicate image module slot {slot!r}: {path}")
        slots.add(slot)
        normalized.append(
            {
                "slot": slot,
                "brief": brief,
                **{
                    field: ([str(entry).strip() for entry in item[field]] if field in {"facts_required", "forbidden_elements"} else str(item[field]).strip())
                    for field in IMAGE_MODULE_FIELDS
                },
            }
        )
    return normalized


def _module_contract(module: dict[str, Any] | str) -> tuple[str, str]:
    """Return a stable slot label and its high-priority visual contract.

    ``str`` remains accepted for old callers/tests; configured generation paths
    pass the complete module object loaded from ``image_modules.json``.
    """

    if isinstance(module, str):
        return module.strip(), f"本次单张图片生成主题：{module.strip()}"
    slot = str(module.get("slot") or "").strip()
    brief = str(module.get("brief") or slot).strip()
    if not slot:
        raise ValueError("Image module requires slot")
    facts = "；".join(str(value).strip() for value in module.get("facts_required", []) if str(value).strip())
    forbidden = "；".join(str(value).strip() for value in module.get("forbidden_elements", []) if str(value).strip())
    contract = (
        "【最高优先级：本槽位任务合同】\n"
        f"槽位：{slot}\n"
        f"模块名称：{brief}\n"
        f"唯一任务目标：{str(module.get('objective') or '').strip()}\n"
        f"消费者问题：{str(module.get('consumer_question') or '').strip()}\n"
        f"构图规则：{str(module.get('layout') or '').strip()}\n"
        f"镜头规则：{str(module.get('camera') or '').strip()}\n"
        f"允许使用的事实字段：{facts or '仅输入商品图可见外观'}\n"
        f"事实缺失时的替代方案：{str(module.get('fallback') or '').strip()}\n"
        f"硬性禁止：{forbidden or '不得编造商品事实'}\n"
        "该合同优先于后续通用模板中的布局建议。只完成本槽位唯一任务，不能把其他槽位的布局、文字机制或装饰带入本图。"
    )
    return slot, contract


def _module_execution_override(module: dict[str, Any] | str) -> str:
    """Return a final, slot-specific override after any platform template text."""

    if isinstance(module, str):
        return ""
    slot = str(module.get("slot") or "").strip()
    forbidden = "；".join(str(value).strip() for value in module.get("forbidden_elements", []) if str(value).strip())
    fallback = str(module.get("fallback") or "").strip()
    return (
        "\n【最终执行覆盖：只执行当前槽位】\n"
        f"当前槽位：{slot}\n"
        f"当前槽位唯一目标：{str(module.get('objective') or '').strip()}\n"
        f"当前槽位构图：{str(module.get('layout') or '').strip()}\n"
        f"当前槽位镜头：{str(module.get('camera') or '').strip()}\n"
        f"字段缺失时只能采用：{fallback}\n"
        f"以下元素绝对禁止出现：{forbidden}\n"
        "即使前面的平台模板提到 Hero、生活场景、卖点、对比、局部放大、标签、图标或其他整组图模块，也不能把它们带入当前槽位，除非当前槽位合同明确允许。"
    )


def image_prompt(
    module_brief: dict[str, Any] | str,
    product_copy: str,
    prompt_template: str,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
    *,
    external_reference_count: int | None = None,
) -> str:
    """把商品信息 TXT 注入选定语言模板，并追加当前图片槽位合同。

    The three text boxes are inserted as the only product-fact source. A slot
    may use a non-factual visual fallback when fields are absent, but may not
    invent dimensions, materials, performance, or other claims.
    """

    template = prompt_template.strip()
    missing = [placeholder for placeholder in PROMPT_PLACEHOLDERS if placeholder not in template]
    if missing:
        raise ValueError(f"Image prompt template is missing placeholders: {', '.join(missing)}")
    language = ImageTextLanguage(image_text_language)
    language_instruction = (
        "生成图片中的标题、卖点、标签及其他可见文案必须使用简体中文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
        if language == ImageTextLanguage.ZH_CN else
        "生成图片中的标题、卖点、标签及其他可见文案必须使用英文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
    )
    copy_quality_instruction = (
        "可见文案质量约束：最多使用 1 条主标题和 3 条短标签，每条短标签不超过 8 个汉字；"
        "所有文字必须逐字取自上述商品标题、商品名称或商品信息中的连续原文，不得自行改写、拼造或生成近似汉字。"
        "不要生成小字号说明段落；如果无法准确排出某段文字，宁可省略该段，也不得输出乱码、伪字或残缺字。"
        if language == ImageTextLanguage.ZH_CN else
        "Visible-copy quality rule: use at most one headline and three short labels, with no more than six words per label. "
        "Copy every visible phrase verbatim from the product title, name, or information above; do not paraphrase or invent text. "
        "Do not create small body-copy paragraphs. If exact legible typesetting is uncertain, omit that phrase instead of rendering broken or pseudo text."
    )
    annotation_quality_instruction = (
        "标注图形质量约束：所有局部放大、编号、尺寸线和连接线都必须服从本槽位任务合同，不能因为通用模板而添加。"
        "允许的连接线只能使用连续实线，起点和终点都必须明确贴合对应元素；禁止虚线、点线、悬空线段、半截箭头和无归属装饰线。"
        "通用模板中的重复图标卡片最多 3 个也不是必选项，合同未要求时不得添加；无法保证完整连接或规整对齐时，直接省略对应装饰。"
        if language == ImageTextLanguage.ZH_CN else
        "Annotation quality rule: every callout, number, dimension line, and connector must follow the slot contract; do not add it merely because a generic template suggests it. "
        "Allowed connectors must be continuous solid lines with both endpoints clearly attached; do not use dashed, dotted, floating, broken, or decorative line fragments. "
        "Repeated icon tiles (even if a generic template allows up to three) are optional and must not be added unless the contract asks for them. Omit decoration when a complete connector or orderly alignment cannot be rendered."
    )
    canvas_instruction = (
        "画布必须按 3:4 竖版构图；商品主体、标题、标签和标注端点均放在中央安全区域，四周保留一致边距。"
        if language == ImageTextLanguage.ZH_CN else ""
    )
    reference_instruction = ""
    if external_reference_count is not None:
        count = max(0, int(external_reference_count))
        external_labels = "、".join(f"@图片{index}" for index in range(2, count + 2)) or "无"
        template_reference_labels = " 、 ".join(
            f"@图片{index}" for index in range(2, count + 2)
        ) or "无外部参考图"
        template = template.replace(
            "@图片2 、 @图片3 、 @图片4",
            template_reference_labels,
        )
        reference_instruction = (
            f"\n实际输入图片角色与数量（此处优先于模板中的泛化编号）：@图片1 是唯一商品主体依据；"
            f"本次实际提供 {count} 张外部版式参考图（{external_labels}），它们仅用于版式、配色和信息层级参考。"
            f"不得假设或引用 @图片{count + 2} 及其后的不存在图片，也不得复制外部参考图中的商品主体、文字、标注线或图标。\n"
        )
    _slot, contract = _module_contract(module_brief)
    fact_guard = (
        "事实来源约束：上方三个输入文本框（商品标题、商品名称、商品信息）是唯一文字事实来源。"
        "文本框明确提供的尺寸、功能、材质、包装、变体等字段必须原样带入并可用于本图；"
        "缺失字段只能按本槽位合同采用非量化、基于输入图可见外观的替代视觉，不得猜测或编造数字、单位、功效、性能、材质、认证或包装内容。"
        if language == ImageTextLanguage.ZH_CN else
        "Fact-source rule: the three input text boxes (title, name, information) are the only factual source."
        " Explicit dimensions, functions, materials, package contents, and variants may be carried into this image;"
        " missing fields may only use the slot contract's non-quantitative, visible-appearance fallback. Never invent numbers, units, benefits, performance, materials, certifications, or package contents."
    )
    # Put the slot contract before the shared platform template so it cannot be
    # diluted by generic Hero/feature/layout instructions in that template.
    return (
        f"{contract}\n{fact_guard}\n\n"
        + template.replace("{{product_copy}}", str(product_copy or "").strip())
        + reference_instruction
        + f"\n本次单张图片生成主题：{_slot}\n"
        + f"图片文案语言：{language.value}。{language_instruction}\n"
        + f"{canvas_instruction}\n{copy_quality_instruction}\n{annotation_quality_instruction}\n"
        + _module_execution_override(module_brief)
    )


def compose_product_copy(
    product_title: str,
    product_name: str,
    product_info: str,
    image_text_language: ImageTextLanguage | str,
) -> str:
    """把最终三项文案整理成模板 ``product_copy`` 的稳定结构。"""

    language = ImageTextLanguage(image_text_language)
    labels = (
        ("商品标题", "商品名称", "商品信息")
        if language == ImageTextLanguage.ZH_CN
        else ("Product title", "Product name", "Product information")
    )
    values = (product_title, product_name, product_info)
    return "\n".join(
        f"{label}：{str(value or '').strip()}"
        for label, value in zip(labels, values, strict=True)
    )


def detail_image_generation_options(
    source: ProductSourceKind | str,
    image_text_language: ImageTextLanguage | str,
) -> dict[str, Any]:
    """返回详情图输出约束；所有中文来源统一使用 3:4 和 3 MiB 上限。"""

    _ = ProductSourceKind(source)
    language = ImageTextLanguage(image_text_language)
    if language == ImageTextLanguage.ZH_CN:
        return {
            "output_size": ZH_DETAIL_OUTPUT_SIZE,
            "request_size": ZH_DETAIL_REQUEST_SIZE,
            "max_output_bytes": DETAIL_MAX_BYTES,
        }
    return {
        "output_size": OUTPUT_SIZE,
        "request_size": REQUEST_SIZE,
        "max_output_bytes": None,
    }


def plain_product_main_image_prompt(
    product_title: str,
    product_copy: str,
) -> str:
    """构建纯白底、无文字商品主图提示词。"""

    return f"""仅依据随请求提供的唯一一张用户输入白底商品主图，生成一张新的 1:1 电商商品主图。
这张输入图是唯一视觉依据；不得引用、模仿或引入任何抓取商品图、外部参考图及其构图、场景、配件或元素。严格保持输入商品的外形、结构、颜色、材质和可见细节，不得改变商品身份，不得增加商品部件。

商品识别标题：{str(product_title or '').strip()}
商品识别描述：{str(product_copy or '').strip()}

整张画布必须是纯白色背景，只展示一个完整商品主体。商品清晰、居中、比例自然且不得裁切，主体约占画布的 75% 至 85%，四周保留均衡白色空间。
不得出现文字、色带、边框、场景、人物、手、道具、装饰、徽章、品牌标志或水印。
"""


def product_main_image_prompt(
    product_title: str,
    product_name: str,
    product_info: str,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> str:
    """构建独立商品主图提示词，不读取或改写现有详情图提示词模板。"""

    language = ImageTextLanguage(image_text_language)
    copy_rule = (
        "所有可见文案必须使用简体中文。顶部标题不超过 12 个汉字，底部商品名称不超过 8 个汉字。"
        if language == ImageTextLanguage.ZH_CN
        else
        "All visible copy must be in English. Use at most 5 words in the top title and 4 words in the bottom product name."
    )
    return f"""仅依据随请求提供的唯一一张用户输入白底商品主图，生成一张新的 1:1 电商商品主图。
这张输入图是唯一视觉依据；不得引用、模仿或引入任何抓取商品图、外部参考图及其构图、场景、配件或元素。严格保持输入商品的外形、结构、颜色、材质和可见细节，不得改变商品身份，不得增加商品部件。

顶部商品标题（必须原样使用，不得改写或与名称互换）：{str(product_title or '').strip()}
底部商品名称（必须原样使用，不得改写或与标题互换）：{str(product_name or '').strip()}
商品信息（仅作为商品事实和视觉设计依据）：{str(product_info or '').strip()}

画面在垂直方向组织为三个横向区域：
1. 顶部是一条高度不超过画面 10% 的极简文字色带。色带使用从输入商品主体主要构成颜色中提取的一种纯色，不使用渐变；根据商品事实提炼“品类 + 特征或用途”的短标题，例如“3D打印创意桌面摆件”，只写一行。
2. 中间区域至少占画面 80%，背景限定为纯白色，只放输入图中的商品主体。商品完整、清晰、居中并成为绝对视觉主体，四周保留均衡白色空间，不添加场景或装饰。
3. 底部是一条高度不超过画面 10% 的极简文字色带。色带同样取自商品主体主要构成颜色，与顶部协调；写具体而简短的商品名称，例如“太空火箭摆件”，只写一行。

上下色带中的文字使用与背景有清晰对比的单色无衬线字体，字号明显小于商品主体，不使用边框、渐变、徽章、卖点列表、水印、品牌标志或其他文案。{copy_rule}
"""


def data_url(path: Path) -> str:
    """把本地参考图编码为 Responses API 可接收的 Data URL。"""

    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def build_image_payload(
    config: dict[str, str], prompt: str, reference_paths: list[Path], request_size: str = REQUEST_SIZE,
) -> dict[str, Any]:
    """创建明确区分文案模型和图片模型的 Responses API 请求体。"""

    content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    content.extend(
        {"type": "input_image", "image_url": data_url(path), "detail": "high"}
        for path in reference_paths
    )
    return {
        "model": config.get("AIHUB_TEXT_MODEL", ""),
        "input": [{"role": "user", "content": content}],
        "tools": [{
            "type": "image_generation",
            "model": config.get("AIHUB_IMAGE_MODEL", ""),
            "action": "generate",
            "quality": "high",
            "size": request_size,
        }],
    }


def _generate_image_from_references(
    config: dict[str, str],
    prompt: str,
    output: Path,
    reference_paths: list[Path],
    retries: int,
    *,
    reference_mode: str,
    white_padding: bool = False,
    output_size: tuple[int, int] = OUTPUT_SIZE,
    request_size: str = REQUEST_SIZE,
    max_output_bytes: int | None = None,
) -> dict[str, Any]:
    """执行一次带图生图轮次；每轮失败后最多自动重试一次。"""

    base_url = config.get("AIHUB_IMAGE_BASE_URL", config.get("AIHUB_BASE_URL", "")).rstrip("/")
    api_key = config.get("AIHUB_IMAGE_API_KEY", config.get("AIHUB_API_KEY", ""))
    text_model = config.get("AIHUB_TEXT_MODEL", "")
    image_model = config.get("AIHUB_IMAGE_MODEL", "")
    if not reference_paths or not all(path.is_file() for path in reference_paths):
        return {"ok": False, "error": "生图输入图片文件缺失，禁止发起请求", "attempts": 0}
    retries = max(0, min(int(retries), 1))
    if not all((base_url, api_key, text_model, image_model)):
        return {"ok": False, "error": "Incomplete AIHUB text/image configuration"}

    def save_encoded(encoded: str) -> tuple[int, int, int]:
        """解码接口图片并完整适配到目标尺寸，不裁掉任何原始内容。"""

        image = Image.open(BytesIO(base64.b64decode(encoded, validate=True))).convert("RGB")
        if image.size != output_size:
            if white_padding:
                background = Image.new("RGB", output_size, "white")
            else:
                background = image.resize(output_size, Image.Resampling.LANCZOS)
                background = background.filter(ImageFilter.GaussianBlur(radius=24))
            foreground = ImageOps.contain(image, output_size, method=Image.Resampling.LANCZOS)
            left = (output_size[0] - foreground.width) // 2
            top = (output_size[1] - foreground.height) // 2
            background.paste(foreground, (left, top))
            image = background
        output.parent.mkdir(parents=True, exist_ok=True)
        if max_output_bytes is None:
            image.save(output, quality=95)
        else:
            for quality in (95, 90, 85, 80, 75, 70):
                buffer = BytesIO()
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
                if buffer.tell() < max_output_bytes:
                    output.write_bytes(buffer.getvalue())
                    break
            else:
                raise RuntimeError(f"Generated image cannot be compressed below {max_output_bytes} bytes")
        return image.width, image.height, output.stat().st_size

    endpoint = "/images/edits" if config.get("AIHUB_IMAGE_BASE_URL") else "/responses"
    last_error = ""
    for attempt in range(1, retries + 2):
        try:
            if endpoint == "/images/edits":
                response = http_multipart_json(
                    f"{base_url}/images/edits",
                    fields={
                        "model": image_model, "prompt": prompt, "quality": "high",
                        "size": request_size, "response_format": "b64_json",
                    },
                    files=[("image[]", path) for path in reference_paths],
                    api_key=api_key, timeout=IMAGE_EDIT_TIMEOUT_SECONDS, retries=0,
                )
                data = response.get("data") or []
                encoded = data[0].get("b64_json", "") if data and isinstance(data[0], dict) else ""
                if not encoded:
                    raise RuntimeError("Images Edits response did not contain data[0].b64_json")
            else:
                response = http_json(
                    f"{base_url}/responses",
                    payload=build_image_payload(config, prompt, reference_paths, request_size),
                    api_key=api_key, timeout=300, retries=0,
                )
                call = next((item for item in response.get("output", []) if item.get("type") == "image_generation_call"), None)
                encoded = call.get("result", "") if isinstance(call, dict) else ""
                if not encoded:
                    output_types = [item.get("type") for item in response.get("output", [])]
                    raise RuntimeError(f"No image_generation_call result; output types={output_types}")
            width, height, file_size_bytes = save_encoded(encoded)
            return {
                "ok": True, "route": endpoint, "reference_mode": reference_mode,
                "image_model": image_model, "output": str(output.resolve()), "width": width,
                "height": height, "file_size_bytes": file_size_bytes, "attempts": attempt,
            }
        except Exception as error:
            last_error = str(error)
            print(f"[!] 图片生成失败 ({attempt}/{retries + 1}): {last_error[:200]}")
            if "401" in last_error or "403" in last_error or "INVALID_API_KEY" in last_error:
                break
            # 本层统一控制“首次请求 + 一次重试”；HTTP 适配器保持 retries=0，避免请求次数被放大。
            # 非瞬态错误沿用旧兼容行为，仍立即进入这唯一一次重试。
            if attempt < retries + 1 and _is_transient_image_error(error):
                delay = _image_retry_delay(error, attempt)
                print(f"[!] 图片服务暂时不可用，将等待 {delay:g} 秒后重试", flush=True)
                time.sleep(delay)
    return {
        "ok": False,
        "orchestrator_model": text_model,
        "image_model": image_model,
        "error": f"{endpoint} failed after {attempt} attempt(s): {last_error}"[:1200],
        "degraded": False,
        "attempts": attempt,
    }


def _is_transient_image_error(error: BaseException) -> bool:
    """判断图片服务错误是否适合在同一轮生成中短暂退避后重试。"""

    if isinstance(error, HttpRequestError):
        status = error.status_code
        return status is None or status == 429 or 500 <= status < 600
    return isinstance(error, (TimeoutError, ConnectionError, OSError))


def _image_retry_delay(error: BaseException, attempt: int) -> float:
    """优先使用服务端 Retry-After，否则采用有限指数退避。"""

    retry_after = getattr(error, "retry_after", None)
    if retry_after is not None:
        try:
            value = float(retry_after)
            if math.isfinite(value) and value > 0:
                return min(value, IMAGE_TRANSIENT_RETRY_MAX_DELAY)
        except (TypeError, ValueError):
            pass
    # 第一次失败默认等待 5 秒，后续轮次继续加倍但不超过 60 秒。
    return min(5.0 * (2 ** max(0, attempt - 1)), IMAGE_TRANSIENT_RETRY_MAX_DELAY)


def generate_detail_image(
    config: dict[str, str], prompt: str, output: Path, reference_paths: list[Path], retries: int = 1,
    *, external_reference_paths: list[Path] | None = None,
    output_size: tuple[int, int] = OUTPUT_SIZE,
    request_size: str = REQUEST_SIZE,
    max_output_bytes: int | None = None,
) -> dict[str, Any]:
    """只用输入图和外部参考图生成详情图，并保留外部参考图门禁。"""

    external_paths = list(external_reference_paths or [])
    if not external_paths:
        return {"ok": False, "error": "缺少有效参考图，禁止发起生图请求", "attempts": 0}
    if not all(path.is_file() for path in external_paths):
        return {"ok": False, "error": "外部商品参考图文件缺失，禁止发起生图请求", "attempts": 0}
    if not all(path in reference_paths for path in external_paths):
        return {"ok": False, "error": "外部商品参考图未包含在生图请求中", "attempts": 0}
    return _generate_image_from_references(
        config,
        prompt,
        output,
        reference_paths,
        retries,
        reference_mode="external_reference_edit",
        output_size=output_size,
        request_size=request_size,
        max_output_bytes=max_output_bytes,
    )


def generate_product_main_image(
    config: dict[str, str],
    prompt: str,
    output: Path,
    input_image: Path,
    retries: int = 1,
) -> dict[str, Any]:
    """仅使用用户输入白底图生成商品主图，接口不接受外部参考图列表。"""

    if not input_image.is_file():
        return {"ok": False, "error": "用户输入白底主图文件缺失，禁止发起生图请求", "attempts": 0}
    return _generate_image_from_references(
        config,
        prompt,
        output,
        [input_image],
        retries,
        reference_mode="input_main_only",
        white_padding=True,
        output_size=PRODUCT_MAIN_OUTPUT_SIZE,
        request_size=PRODUCT_MAIN_REQUEST_SIZE,
        max_output_bytes=PRODUCT_MAIN_MAX_BYTES,
    )
