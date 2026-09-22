"""构建生图提示词，并路由支持参考图的图片生成请求。"""

from __future__ import annotations

import base64
import json
import time
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps

from app.domain.contracts import ImageTextLanguage
from app.http_client import http_json, http_multipart_json

OUTPUT_SIZE = (1536, 864)
REQUEST_SIZE = "1536x864"
PROMPT_PLACEHOLDERS = ("{{product_copy}}",)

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
        "生成图片中的标题、卖点、标签及其他可见文案必须使用英文；品牌名、型号和计量单位按商品事实原样保留，避免无意中英文混排。"
    )
    return (
        template.replace("{{product_copy}}", str(product_copy or "").strip())
        + f"\n本次单张图片生成主题：{module_brief.strip()}\n图片文案语言：{language.value}。{language_instruction}\n"
    )


def data_url(path: Path) -> str:
    """把本地参考图编码为 Responses API 可接收的 Data URL。"""

    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def build_image_payload(config: dict[str, str], prompt: str, reference_paths: list[Path]) -> dict[str, Any]:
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
            "size": REQUEST_SIZE,
        }],
    }


def generate_detail_image(
    config: dict[str, str], prompt: str, output: Path, reference_paths: list[Path], retries: int = 3
) -> dict[str, Any]:
    """生成单张图片，优先携带参考图编辑，失败后降级为纯提示词生图。"""

    base_url = config.get("AIHUB_IMAGE_BASE_URL", config.get("AIHUB_BASE_URL", "")).rstrip("/")
    api_key = config.get("AIHUB_IMAGE_API_KEY", config.get("AIHUB_API_KEY", ""))
    text_model = config.get("AIHUB_TEXT_MODEL", "")
    image_model = config.get("AIHUB_IMAGE_MODEL", "")
    if not all((base_url, api_key, text_model, image_model)):
        return {"ok": False, "error": "Incomplete AIHUB text/image configuration"}

    def save_encoded(encoded: str) -> tuple[int, int]:
        """解码接口图片并完整适配到 16:9，不裁掉任何原始内容。"""

        image = Image.open(BytesIO(base64.b64decode(encoded, validate=True))).convert("RGB")
        if image.size != OUTPUT_SIZE:
            background = image.resize(OUTPUT_SIZE, Image.Resampling.LANCZOS)
            background = background.filter(ImageFilter.GaussianBlur(radius=24))
            foreground = ImageOps.contain(image, OUTPUT_SIZE, method=Image.Resampling.LANCZOS)
            left = (OUTPUT_SIZE[0] - foreground.width) // 2
            top = (OUTPUT_SIZE[1] - foreground.height) // 2
            background.paste(foreground, (left, top))
            image = background
        output.parent.mkdir(parents=True, exist_ok=True)
        image.save(output, quality=95)
        return image.width, image.height

    responses_error = "Skipped because an independent Images API is configured"
    edits_error = "Not attempted"
    if config.get("AIHUB_IMAGE_BASE_URL") and reference_paths:
        try:
            response = http_multipart_json(
                f"{base_url}/images/edits",
                fields={
                    "model": image_model,
                    "prompt": prompt,
                    "quality": "high",
                    "size": REQUEST_SIZE,
                    "response_format": "b64_json",
                },
                files=[("image[]", path) for path in reference_paths],
                api_key=api_key,
                timeout=600,
            )
            data = response.get("data") or []
            encoded = data[0].get("b64_json", "") if data and isinstance(data[0], dict) else ""
            if not encoded:
                raise RuntimeError("Images Edits response did not contain data[0].b64_json")
            width, height = save_encoded(encoded)
            return {
                "ok": True, "route": "/images/edits", "reference_mode": "input_images",
                "image_model": image_model, "output": str(output.resolve()), "width": width,
                "height": height, "attempts": 1,
            }
        except Exception as error:
            edits_error = str(error)
            print(f"[!] 参考图编辑接口失败，降级到纯提示词生图: {edits_error[:200]}")
    elif not config.get("AIHUB_IMAGE_BASE_URL"):
        try:
            response = http_json(
                f"{base_url}/responses", payload=build_image_payload(config, prompt, reference_paths),
                api_key=api_key, timeout=300,
            )
            call = next((item for item in response.get("output", []) if item.get("type") == "image_generation_call"), None)
            if call and call.get("result"):
                width, height = save_encoded(call["result"])
                return {
                    "ok": True, "route": "/responses", "reference_mode": "input_images",
                    "response_id": response.get("id"), "orchestrator_model": response.get("model", text_model),
                    "image_model": image_model, "output": str(output.resolve()), "width": width,
                    "height": height, "attempts": 1,
                }
            output_types = [item.get("type") for item in response.get("output", [])]
            responses_error = f"No image_generation_call result; output types={output_types}"
        except Exception as error:
            responses_error = str(error)

    last_error = ""
    for attempt in range(1, retries + 1):
        try:
            response = http_json(
                f"{base_url}/images/generations",
                payload={
                    "model": image_model, "prompt": prompt, "quality": "high",
                    "size": REQUEST_SIZE, "response_format": "b64_json",
                },
                api_key=api_key,
                timeout=300,
            )
            data = response.get("data") or []
            encoded = data[0].get("b64_json", "") if data and isinstance(data[0], dict) else ""
            if not encoded:
                raise RuntimeError("Images API response did not contain data[0].b64_json")
            width, height = save_encoded(encoded)
            return {
                "ok": True, "route": "/images/generations", "reference_mode": "prompt_only_fallback",
                "edits_error": edits_error[:500], "responses_error": responses_error[:500],
                "image_model": image_model, "output": str(output.resolve()), "width": width,
                "height": height, "attempts": attempt,
            }
        except Exception as error:
            last_error = str(error)
            print(f"[!] 生图请求记录 ({attempt}/{retries}): {last_error[:200]}")
            if "401" in last_error or "403" in last_error or "INVALID_API_KEY" in last_error:
                break
            if attempt < retries:
                time.sleep(min(2 ** attempt * 2, 20))
    return {
        "ok": False,
        "orchestrator_model": text_model,
        "image_model": image_model,
        "error": f"Edits: {edits_error}; Responses: {responses_error}; Images API after {retries} attempts: {last_error}"[:1200],
        "degraded": True,
    }
