"""构建生图提示词，并路由支持参考图的图片生成请求。"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps

from app.domain.contracts import ImageTextLanguage
from app.http_client import http_json, http_multipart_json

OUTPUT_SIZE = (1536, 864)
REQUEST_SIZE = "1536x864"
PROMPT_PLACEHOLDERS = ("{{product_copy}}",)
PRODUCT_MAIN_PLAIN_SLOT = "00_product_main_plain"
PRODUCT_MAIN_TEXT_SLOT = "00_product_main_text"
PRODUCT_MAIN_SLOTS = (PRODUCT_MAIN_PLAIN_SLOT, PRODUCT_MAIN_TEXT_SLOT)
PRODUCT_MAIN_OUTPUT_SIZE = (480, 480)
PRODUCT_MAIN_REQUEST_SIZE = "1024x1024"
PRODUCT_MAIN_MAX_BYTES = 3 * 1024 * 1024


def load_image_modules(path: Path) -> list[dict[str, str]]:
    """从配置文件加载图片槽位，避免在流程代码中写死商品或模块提示。"""

    value = json.loads(path.read_text(encoding="utf-8-sig"))
    modules = value.get("modules") if isinstance(value, dict) else None
    if not isinstance(modules, list) or not modules:
        raise ValueError(f"Image module configuration must contain a non-empty modules list: {path}")
    normalized: list[dict[str, str]] = []
    slots: set[str] = set()
    for index, item in enumerate(modules, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Image module {index} must be an object: {path}")
        slot = str(item.get("slot") or "").strip()
        brief = str(item.get("brief") or "").strip()
        if not slot or not brief:
            raise ValueError(f"Image module {index} requires slot and brief: {path}")
        if slot in slots:
            raise ValueError(f"Duplicate image module slot {slot!r}: {path}")
        slots.add(slot)
        normalized.append({"slot": slot, "brief": brief})
    return normalized


def image_prompt(
    module_brief: str,
    product_copy: str,
    prompt_template: str,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> str:
    """把商品信息 TXT 注入选定语言模板，并追加当前图片主题。"""

    template = prompt_template.strip()
    missing = [placeholder for placeholder in PROMPT_PLACEHOLDERS if placeholder not in template]
    if missing:
        raise ValueError(f"Image prompt template is missing placeholders: {', '.join(missing)}")
    language = ImageTextLanguage(image_text_language)
    language_instruction = (
        "生成图片中的标题、卖点、标签及其他可见文案必须使用简体中文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
        if language == ImageTextLanguage.ZH_CN else
        "生成图片中的标题、卖点、标签及其他可见文案必须使用简体中文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
        #"生成图片中的标题、卖点、标签及其他可见文案必须使用英文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
    )
    return (
        template.replace("{{product_copy}}", str(product_copy or "").strip())
        + f"\n本次单张图片生成主题：{module_brief.strip()}\n图片文案语言：{language.value}。{language_instruction}\n"
    )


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
    product_copy: str,
    image_text_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> str:
    """构建独立商品主图提示词，不读取或改写现有详情图提示词模板。"""

    language = ImageTextLanguage(image_text_language)
    copy_rule = (
        "所有可见文案必须使用简体中文。顶部标题不超过 12 个汉字，底部商品名称不超过 8 个汉字。"
        if language == ImageTextLanguage.ZH_CN
        else
        "所有可见文案必须使用简体中文。顶部标题不超过 12 个汉字，底部商品名称不超过 8 个汉字。"
        #"All visible copy must be in English. Use at most 5 words in the top title and 4 words in the bottom product name."
    )
    return f"""仅依据随请求提供的唯一一张用户输入白底商品主图，生成一张新的 1:1 电商商品主图。
这张输入图是唯一视觉依据；不得引用、模仿或引入任何抓取商品图、外部参考图及其构图、场景、配件或元素。严格保持输入商品的外形、结构、颜色、材质和可见细节，不得改变商品身份，不得增加商品部件。

商品识别标题：{str(product_title or '').strip()}
商品识别描述：{str(product_copy or '').strip()}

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
                    api_key=api_key, timeout=600, retries=0,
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
    return {
        "ok": False,
        "orchestrator_model": text_model,
        "image_model": image_model,
        "error": f"{endpoint} failed after {attempt} attempt(s): {last_error}"[:1200],
        "degraded": False,
        "attempts": attempt,
    }


def generate_detail_image(
    config: dict[str, str], prompt: str, output: Path, reference_paths: list[Path], retries: int = 1,
    *, external_reference_paths: list[Path] | None = None,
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
