"""亚马逊同类商品自动化 MVP。

主要功能：读取本地 Elasticsearch 中的 Amazon US 商品，使用文本与轻量图片向量做
相关性评估，按可用热度字段生成低置信度 Top 10，调用 GPT 生成 Listing，调用
Responses API 生成四张参考图驱动的营销图，最后输出批量导入草稿。

"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import math
import re
import shutil
import stat
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from PIL import Image, ImageOps


ROOT = Path(__file__).resolve().parent
DEFAULT_ES_URL = "http://192.168.1.5:9277/ecom_amazon"
RESOURCE_DIR = ROOT / "resources"
INITIAL_SAMPLE_DIR = RESOURCE_DIR / "initial-samples"


def project_file(name: str) -> Path:
    """Resolve project inputs from the sample folder, with root compatibility fallback."""

    sample_path = INITIAL_SAMPLE_DIR / name
    legacy_sample_path = ROOT / "initial-samples" / name
    if sample_path.exists():
        return sample_path
    return legacy_sample_path if legacy_sample_path.exists() else ROOT / name


SEED_TXT = project_file("Amazon_Listing_Copy_CN_EN.txt")
ASSET_GUIDE = project_file("Asset_Usage_Guide.txt")
SEED_IMAGE = INITIAL_SAMPLE_DIR / "图片1.jpg"
REFERENCE_IMAGES = [RESOURCE_DIR / "reference-images" / f"图片{i}.jpg" for i in range(2, 5)]
IMPORT_TEMPLATE = RESOURCE_DIR / "批量导入模板.xlsx"


@dataclass
class Product:
    """保存从 Elasticsearch 规范化后的核心商品字段与排名特征。"""

    asin: str
    title: str
    url: str
    bought_text: str
    bought_count: int
    rating: float
    review_count: int
    price_text: str
    price: float | None
    categories: list[str]
    bullet_text: str
    image_urls: list[str]
    scraped_at: str
    parent_asin: str = ""
    brand: str = ""
    description: str = ""
    aplus_text: str = ""
    bsr: str = ""
    availability: str = ""
    sponsored: bool = False
    text_similarity: float = 0.0
    image_similarity: float | None = None
    hot_score: float = 0.0
    final_score: float = 0.0
    confidence: str = "low"


def load_dotenv(path: Path) -> dict[str, str]:
    """读取简单 KEY=VALUE 配置，并去除包裹值的单引号或双引号。"""

    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def http_json(
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    api_key: str = "",
    timeout: int = 60,
    retries: int = 2,
) -> dict[str, Any]:
    """通过标准库发送 JSON 请求，避免把 API Key 写入日志。"""

    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
    }
    body = None
    method = "GET"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        method = "POST"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for attempt in range(retries + 1):
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            excerpt = exc.read().decode("utf-8", errors="replace")[:1200]
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if retryable and attempt < retries:
                retry_after = exc.headers.get("Retry-After", "")
                try:
                    delay = min(float(retry_after), 30.0) if retry_after else min(2 ** (attempt + 1), 10)
                except ValueError:
                    delay = min(2 ** (attempt + 1), 10)
                time.sleep(delay)
                continue
            raise RuntimeError(f"HTTP {exc.code} after {attempt + 1} attempt(s): {excerpt}") from exc
        except (URLError, TimeoutError, ConnectionResetError, OSError) as exc:
            if attempt < retries:
                time.sleep(min(2 ** (attempt + 1), 10))
                continue
            reason = getattr(exc, "reason", str(exc))
            raise RuntimeError(f"无法访问 {url} after {attempt + 1} attempt(s): {reason}") from exc
    raise RuntimeError(f"无法访问 {url}")


def fetch_products(es_url: str, products_json: str = "") -> list[dict[str, Any]]:
    """从 Elasticsearch 索引一次读取当前 MVP 所需的全部记录。"""

    if products_json:
        path = Path(products_json)
        if not path.is_absolute():
            path = ROOT / path
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, list):
            raise RuntimeError(f"商品 JSON 必须是数组: {path}")
        return value

    result = http_json(
        f"{es_url.rstrip('/')}/_search",
        payload={"size": 1000, "query": {"match_all": {}}},
        timeout=60,
    )
    return [hit.get("_source", {}) for hit in result.get("hits", {}).get("hits", [])]


def parse_compact_count(value: Any) -> int:
    """将 Amazon 的 4K+、10K+ 等购买量文本转换成可比较整数。"""

    text = str(value or "").upper().replace(",", "")
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KMB]?)", text)
    if not match:
        return 0
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return int(float(match.group(1)) * multiplier[match.group(2)])


def parse_price(value: Any) -> float | None:
    """从带促销文字的美元价格中提取第一个数值。"""

    match = re.search(r"\$\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)", str(value or ""))
    return float(match.group(1).replace(",", "")) if match else None


def normalize_product(raw: dict[str, Any]) -> Product:
    """把当前索引字段映射为稳定的内部 Product 数据结构。"""

    pictures = raw.get("designExtension", {}).get("design_pictures", [])
    return Product(
        asin=str(raw.get("id") or ""),
        title=str(raw.get("title") or "").strip(),
        url=str(raw.get("url") or "").strip(),
        bought_text=str(raw.get("bought") or ""),
        bought_count=parse_compact_count(raw.get("bought")),
        rating=float(raw.get("rating") or 0),
        review_count=int(raw.get("commentCount") or 0),
        price_text=str(raw.get("pricing") or ""),
        price=parse_price(raw.get("pricing")),
        categories=[str(item) for item in raw.get("categories", []) if item],
        bullet_text=str(raw.get("summary") or "\n".join(raw.get("bullet_points") or [])).strip(),
        image_urls=[str(item) for item in pictures if item],
        scraped_at=str(raw.get("scraped_at") or ""),
        parent_asin=str(raw.get("parent_asin") or ""),
        brand=str(raw.get("brand") or ""),
        description=str(raw.get("description") or ""),
        aplus_text=str(raw.get("aplus_text") or ""),
        bsr=str(raw.get("bsr") or ""),
        availability=str(raw.get("availability") or ""),
        sponsored=bool(raw.get("sponsored")),
    )


def english_tokens(text: str) -> set[str]:
    """提取用于 MVP 文本相关性计算的英文关键词集合。"""

    stopwords = {
        "a", "an", "and", "for", "in", "of", "or", "the", "to", "with",
        "toy", "gift", "colorful", "printed", "play",
    }
    return {token for token in re.findall(r"[a-z0-9]+", text.lower()) if len(token) > 2 and token not in stopwords}


def jaccard_similarity(left: str, right: str) -> float:
    """计算两个英文文本关键词集合的 Jaccard 相似度。"""

    a, b = english_tokens(left), english_tokens(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def image_vector(image: Image.Image) -> list[float]:
    """生成轻量视觉向量：低分辨率颜色布局与 RGB 直方图。

    该向量用于无深度学习依赖的 dry-run；生产版本应替换成 OpenCLIP/SigLIP。
    """

    rgb = ImageOps.fit(image.convert("RGB"), (16, 16))
    layout = [channel / 255.0 for pixel in rgb.getdata() for channel in pixel]
    histogram = rgb.histogram()
    hist_total = sum(histogram) or 1
    return layout + [value / hist_total for value in histogram]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    """计算两个等长图片向量的余弦相似度。"""

    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return dot / (left_norm * right_norm) if left_norm and right_norm else 0.0


def download_image_vector(url: str, timeout: int = 20) -> list[float] | None:
    """下载竞品主图并生成轻量视觉向量；单图失败不会阻断整批任务。"""

    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
        with urlopen(request, timeout=timeout) as response:
            return image_vector(Image.open(BytesIO(response.read())))
    except Exception:
        return None


def percentile_ranks(values: list[float]) -> list[float]:
    """将一组业务指标转换成 0 到 1 的分位排名，降低量纲影响。"""

    if not values:
        return []
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    denominator = max(len(values) - 1, 1)
    for rank, index in enumerate(order):
        ranks[index] = rank / denominator
    return ranks


def rank_products(products: list[Product], seed_title: str, seed_image: Path) -> list[Product]:
    """计算文本、图片和可用热度指标，并输出Top 10。"""

    seed_vector = image_vector(Image.open(seed_image))
    bought_ranks = percentile_ranks([float(item.bought_count) for item in products])
    review_ranks = percentile_ranks([math.log1p(max(item.review_count, 0)) for item in products])
    rating_ranks = percentile_ranks([item.rating for item in products])

    for index, product in enumerate(products):
        product.text_similarity = jaccard_similarity(
            seed_title, " ".join([product.title, *product.categories, product.bullet_text])
        )
        product.hot_score = (
            0.60 * bought_ranks[index]
            + 0.25 * review_ranks[index]
            + 0.15 * rating_ranks[index]
        )

    # Dry-run 只下载最可能进入榜单的 40 张主图，避免无意义地拉取整个无关索引。
    visual_candidates = sorted(
        products,
        key=lambda item: (item.text_similarity, item.hot_score),
        reverse=True,
    )[:40]
    for product in visual_candidates:
        if product.image_urls:
            candidate_vector = download_image_vector(product.image_urls[0])
            product.image_similarity = (
                cosine_similarity(seed_vector, candidate_vector) if candidate_vector else None
            )

    for product in products:
        visual = product.image_similarity or 0.0
        product.final_score = 0.75 * product.hot_score + 0.20 * product.text_similarity + 0.05 * visual
        product.confidence = "low: no relevant product candidates, BSR, or history"
    return sorted(products, key=lambda item: item.final_score, reverse=True)[:10]


def extract_seed_content(text: str) -> dict[str, str]:
    """从现有中英文 Listing 文件提取英文标题、五点和产品描述。"""

    def section(start: str, end: str) -> str:
        match = re.search(re.escape(start) + r"\s*(.*?)\s*" + re.escape(end), text, re.S)
        return match.group(1).strip() if match else ""

    return {
        "title": section("【Suggested Title | English】", "【五点描述｜中文】"),
        "bullets": section("【Bullet Points | English】", "【产品描述｜中文】"),
        "description": section("【Product Description | English】", "【搜索词建议｜中文】"),
        "search_terms": section("【Search Terms | English】", "【属性建议】"),
    }


def extract_json_object(text: str) -> dict[str, Any] | None:
    """从模型文本响应中提取首个 JSON 对象。"""

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.S)
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None


def generate_listing(
    config: dict[str, str],
    seed: dict[str, str],
    asset_guide: str,
    top_products: list[Product],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """调用兼容 Chat Completions 的 GPT 接口生成结构化英文 Listing。"""

    fallback = {
        "title": seed["title"],
        "bullet_points": [re.sub(r"^\d+\.\s*", "", line) for line in seed["bullets"].splitlines() if line.strip()],
        "description": seed["description"],
        "search_terms": seed["search_terms"],
    }
    base_url = config.get("AIHUB_BASE_URL", "").rstrip("/")
    api_key = config.get("AIHUB_API_KEY", "")
    model = config.get("AIHUB_TEXT_MODEL", "")
    fallback_models = [
        value.strip()
        for value in config.get("AIHUB_TEXT_FALLBACK_MODELS", "").split(",")
        if value.strip()
    ]
    models = list(dict.fromkeys([model, *fallback_models]))
    if not (base_url and api_key and model):
        return fallback, {"ok": False, "error": "AIHUB text configuration is incomplete", "fallback": True}

    competitors = [
        {"asin": p.asin, "title": p.title, "bullets": p.bullet_text[:1200]}
        for p in top_products
    ]
    prompt = f"""You are preparing an original Amazon US listing for a physical 3D-printed product.
Use only confirmed product facts. Do not copy competitor wording, mention competitor brands, invent age ranges,
safety certifications, included accessories, materials, weight, or features. Return JSON only with keys title,
bullet_points (exactly 5 strings), description, search_terms.

Confirmed seed listing:
{json.dumps(seed, ensure_ascii=False)}

Confirmed asset guide:
{asset_guide}

Low-confidence public Amazon market examples (use them for market vocabulary and formatting patterns only; do
not copy wording or transfer unconfirmed product claims):
{json.dumps(competitors, ensure_ascii=False)}
"""
    attempts = []
    for candidate in models:
        payload = {
            "model": candidate,
            "messages": [
                {"role": "system", "content": "Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
        }
        try:
            response = http_json(
                f"{base_url}/chat/completions", payload=payload, api_key=api_key, timeout=180
            )
            content = response["choices"][0]["message"]["content"]
            parsed = extract_json_object(content)
            if not parsed:
                raise RuntimeError("模型返回内容不是可解析的 JSON")
            attempts.append({"model": candidate, "ok": True})
            return parsed, {
                "ok": True,
                "model": response.get("model", candidate),
                "response_id": response.get("id"),
                "fallback": False,
                "attempts": attempts,
            }
        except Exception as exc:
            attempts.append({"model": candidate, "ok": False, "error": str(exc)[:500]})
    return fallback, {
        "ok": False,
        "error": "All configured text models failed",
        "model": model,
        "fallback": True,
        "attempts": attempts,
    }


def image_prompt(module: str, listing_title: str) -> str:
    """为指定图片槽位生成保留用户要求的结构化英文/中文混合提示词。"""

    return f"""Generate an image with the following prompt, dont change it(DO NOT CHANGE THIS PROMPT, IT'S ALREADY AN IMPROVED PROMPT) -

商品主体来源：以 @图片1 为商品主体来源。
视觉参考：参考 @图片2、@图片3、@图片4 的版式构图与视觉风格。
生成目标：生成适配亚马逊美国站的英文卖点图。
当前输出模块：{module}
产品文案：{listing_title}
商品一致性：保持 @图片1 中商品的款式、颜色及细节不变。
整体效果：整体呈现清晰，符合美国亚马逊浏览习惯和审美。
广告图建议：no extra unrelated text, no watermarks, no unrelated logos. use clean composition, strong color direction.
aspect ratio: 16:9
Avoid: 改变商品主体的款式、颜色或细节；加入 @图片1 中不存在的配件、功能、变体、装饰或宣传效果；具体适龄宣称；安全认证；水印；无关 Logo；未经验证的事实或卖点。
"""


def data_url(path: Path) -> str:
    """将本地参考图转换成 Responses API 可接受的 Data URL。"""

    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def generate_one_image(
    config: dict[str, str], prompt: str, output: Path
) -> dict[str, Any]:
    """通过 `/responses` image_generation 工具生成单图，并裁切为 16:9。"""

    base_url = config.get("AIHUB_IMAGE_BASE_URL", config.get("AIHUB_BASE_URL", "")).rstrip("/")
    api_key = config.get("AIHUB_IMAGE_API_KEY", config.get("AIHUB_API_KEY", ""))
    text_model = config.get("AIHUB_TEXT_MODEL", "")
    image_model = config.get("AIHUB_IMAGE_MODEL", "")
    if not (base_url and api_key and text_model and image_model):
        return {"ok": False, "error": "AIHUB image configuration is incomplete"}
    content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    for path in [SEED_IMAGE, *REFERENCE_IMAGES]:
        content.append({"type": "input_image", "image_url": data_url(path), "detail": "high"})
    payload = {
        "model": text_model,
        "input": [{"role": "user", "content": content}],
        "tools": [{"type": "image_generation", "model": image_model, "action": "generate", "quality": "high", "size": "auto"}],
    }
    try:
        response = http_json(f"{base_url}/responses", payload=payload, api_key=api_key, timeout=600)
        call = next(
            (item for item in response.get("output", []) if item.get("type") == "image_generation_call"),
            None,
        )
        if not call or not call.get("result"):
            types = [item.get("type") for item in response.get("output", [])]
            raise RuntimeError(f"响应未包含 image_generation_call，output types={types}")
        raw = base64.b64decode(call["result"], validate=True)
        image = Image.open(BytesIO(raw)).convert("RGB")
        target_height = int(image.width * 9 / 16)
        if target_height <= image.height:
            top = (image.height - target_height) // 2
            image = image.crop((0, top, image.width, top + target_height))
        else:
            target_width = int(image.height * 16 / 9)
            left = (image.width - target_width) // 2
            image = image.crop((left, 0, left + target_width, image.height))
        output.parent.mkdir(parents=True, exist_ok=True)
        image.save(output, quality=95)
        return {
            "ok": True,
            "orchestrator_model": response.get("model", text_model),
            "image_model": image_model,
            "response_id": response.get("id"),
            "width": image.width,
            "height": image.height,
            "output": str(output.resolve()),
        }
    except Exception as exc:
        return {"ok": False, "orchestrator_model": text_model, "image_model": image_model, "error": str(exc)[:1200]}


def write_top_csv(products: list[Product], destination: Path) -> None:
    """输出便于人工检查或二次处理的 Top 10 CSV。"""

    fields = list(asdict(products[0]).keys()) if products else []
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for product in products:
            row = asdict(product)
            row["categories"] = json.dumps(row["categories"], ensure_ascii=False)
            row["image_urls"] = json.dumps(row["image_urls"], ensure_ascii=False)
            writer.writerow(row)


def write_review_excel(
    destination: Path,
    products: list[Product],
    listing: dict[str, Any],
    listing_meta: dict[str, Any],
    image_results: list[dict[str, Any]],
) -> None:
    """创建用于人工审核的 Excel，分别展示排名、文案、图片和阻塞项。"""

    workbook = Workbook()
    ranking = workbook.active
    ranking.title = "低置信度Top10"
    headers = [
        "排名", "ASIN", "标题", "bought", "评分", "评论数", "价格", "类目",
        "文本相似度", "图片相似度", "热度分", "最终分", "置信度", "URL",
    ]
    ranking.append(headers)
    for index, item in enumerate(products, 1):
        ranking.append([
            index, item.asin, item.title, item.bought_text, item.rating, item.review_count,
            item.price_text, " > ".join(item.categories), item.text_similarity,
            item.image_similarity, item.hot_score, item.final_score, item.confidence, item.url,
        ])

    copy_sheet = workbook.create_sheet("GPT文案审核")
    copy_sheet.append(["字段", "生成内容", "审核结果", "修改意见"])
    copy_sheet.append(["标题", listing.get("title", ""), "待审核", ""])
    bullets = listing.get("bullet_points", [])
    if isinstance(bullets, str):
        bullets = [line for line in bullets.splitlines() if line.strip()]
    for index, bullet in enumerate(bullets, 1):
        copy_sheet.append([f"五点{index}", bullet, "待审核", ""])
    copy_sheet.append(["详情描述", listing.get("description", ""), "待审核", ""])
    copy_sheet.append(["搜索词", listing.get("search_terms", ""), "待审核", ""])
    copy_sheet.append(["GPT状态", json.dumps(listing_meta, ensure_ascii=False), "", ""])

    image_sheet = workbook.create_sheet("图片审核")
    image_sheet.append(["图片槽位", "生成状态", "本地文件", "错误", "审核结果", "修改意见"])
    for item in image_results:
        image_sheet.append([
            item.get("slot"), item.get("ok"), item.get("output", ""), item.get("error", ""),
            "待审核" if item.get("ok") else "生成失败", "",
        ])

    blockers = workbook.create_sheet("阻塞项")
    blockers.append(["级别", "项目", "说明"])
    blockers.append(["警告", "候选相关性", "候选类目和商品类型仍需人工确认；当前排名不能直接视为真实爆品 Top 10"])
    blockers.append(["警告", "排名字段", "缺少 BSR 和历史快照，本次只使用 bought、评论数和评分"])
    blockers.append(["阻塞最终导入", "OSS", "本次使用本地图片路径；正式导入前需要长期 HTTPS URL"])
    blockers.append(["阻塞最终导入", "业务字段", "价格、库存、品牌 ID、类目 ID 等未知字段不得由 GPT 猜测"])

    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for column in sheet.columns:
            letter = column[0].column_letter
            width = min(max(len(str(cell.value or "")) for cell in column) + 2, 60)
            sheet.column_dimensions[letter].width = max(width, 12)
            for cell in column:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    workbook.save(destination)


def write_import_draft(
    destination: Path, listing: dict[str, Any], image_results: list[dict[str, Any]]
) -> None:
    """复制现有批量模板并只填写可确认字段，避免伪造价格、库存和平台 ID。"""

    shutil.copy2(IMPORT_TEMPLATE, destination)
    destination.chmod(destination.stat().st_mode | stat.S_IWRITE)
    workbook = load_workbook(destination)
    sheet = workbook["0"]
    successful_images = [item.get("output", "") for item in image_results if item.get("ok") and item.get("output")]
    if not successful_images:
        fallback_images = [str(SEED_IMAGE.resolve())] + [str(p.resolve()) for p in REFERENCE_IMAGES]
        successful_images = fallback_images[:4]

    title = str(listing.get("title") or "")[:150]
    bullets = listing.get("bullet_points", [])
    if isinstance(bullets, list):
        detail = "\n".join(str(item) for item in bullets)
    else:
        detail = str(bullets)
    description = str(listing.get("description") or "")

    sheet.cell(3, 1, "SAMPLE-PRODUCT-001")
    sheet.cell(3, 2, title)
    sheet.cell(3, 4, str(SEED_IMAGE.resolve()))
    sheet.cell(3, 6, "8.91*21.14*1.14")
    sheet.cell(3, 7, "color:multicolor")
    sheet.cell(3, 8, str(SEED_IMAGE.resolve()))
    sheet.cell(3, 13, "SAMPLE-PRODUCT-001-VARIANT")
    sheet.cell(3, 17, ",".join(successful_images))
    sheet.cell(3, 18, ",".join(successful_images))
    sheet.cell(3, 19, f"{detail}\n\n{description}".strip())
    workbook.save(destination)


def save_json(path: Path, value: Any) -> None:
    """以 UTF-8 格式保存可审计的 JSON 中间结果。"""

    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def run(args: argparse.Namespace) -> int:
    """编排一次完整 MVP 运行并生成所有本地审计产物。"""

    started = datetime.now().astimezone()
    output_dir = ROOT / "output" / f"run-{started:%Y%m%d-%H%M%S}"
    output_dir.mkdir(parents=True, exist_ok=False)
    config = load_dotenv(ROOT / ".env")
    seed_text = SEED_TXT.read_text(encoding="utf-8-sig")
    seed = extract_seed_content(seed_text)
    asset_guide = ASSET_GUIDE.read_text(encoding="utf-8-sig")

    print("[1/6] 读取浏览器 JSON 数据" if args.products_json else "[1/6] 读取 Elasticsearch 数据", flush=True)
    raw_products = fetch_products(args.es_url, args.products_json)
    products = [normalize_product(item) for item in raw_products]
    save_json(output_dir / "raw_products.json", raw_products)

    print("[2/6] 计算低置信度 Top 10（含主图轻量向量）", flush=True)
    top_products = rank_products(products, seed["title"], SEED_IMAGE)
    write_top_csv(top_products, output_dir / "top10_low_confidence.csv")

    print("[3/6] 调用 GPT 生成 Listing", flush=True)
    listing, listing_meta = generate_listing(config, seed, asset_guide, top_products)
    save_json(output_dir / "generated_listing.json", listing)
    save_json(output_dir / "generated_listing.meta.json", listing_meta)

    image_results: list[dict[str, Any]] = []
    modules = [
        ("01_hero", "Hero 模块，突出商品主体和产品定位"),
        ("02_features_compare", "卖点模块，仅突出样例中已确认的可见细节与产品事实"),
        ("03_lifestyle_brand", "生活方式模块，仅采用样例文案明确支持的使用场景"),
        ("04_core_benefit", "核心卖点模块，聚焦一个最重要卖点并保持信息简洁"),
    ]
    prompt_dir = output_dir / "prompts"
    prompt_dir.mkdir()
    if args.skip_images:
        print("[4/6] 已按参数跳过真实生图", flush=True)
        for slot, module in modules:
            prompt = image_prompt(module, str(listing.get("title") or seed["title"]))
            (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
            image_results.append({"slot": slot, "ok": False, "error": "skipped by --skip-images"})
    else:
        print("[4/6] 调用 Responses API 生成四张 16:9 图片", flush=True)
        for index, (slot, module) in enumerate(modules, 1):
            prompt = image_prompt(module, str(listing.get("title") or seed["title"]))
            (prompt_dir / f"{slot}.txt").write_text(prompt, encoding="utf-8")
            print(f"  - 图片 {index}/4: {slot}", flush=True)
            result = generate_one_image(config, prompt, output_dir / "images" / f"{slot}.jpg")
            result["slot"] = slot
            image_results.append(result)
            save_json(output_dir / f"{slot}.response.json", result)

    print("[5/6] 生成审核 Excel 和批量导入草稿", flush=True)
    write_review_excel(
        output_dir / "人工审核.xlsx", top_products, listing, listing_meta, image_results
    )
    write_import_draft(output_dir / "批量导入草稿.xlsx", listing, image_results)

    api_failed = not listing_meta.get("ok") or any(not item.get("ok") for item in image_results)
    report = {
        "status": "completed_with_failures" if api_failed else "completed_with_low_confidence",
        "started_at": started.isoformat(),
        "finished_at": datetime.now().astimezone().isoformat(),
        "source": "browser_json:" + str(Path(args.products_json).resolve()) if args.products_json else args.es_url,
        "source_records": len(products),
        "invalid_negative_review_counts": sum(p.review_count < 0 for p in products),
        "top_count": len(top_products),
        "relevant_candidate_count": sum(p.text_similarity > 0 for p in products),
        "ranking_confidence": "low",
        "ranking_reason": (
            "browser data is a single snapshot without reliable BSR or history"
            if args.products_json
            else "source contains organizer products only; no BSR or history"
        ),
        "listing": listing_meta,
        "images": image_results,
        "oss_used": False,
        "import_ready": False,
        "output_dir": str(output_dir.resolve()),
    }
    save_json(output_dir / "run_report.json", report)
    print("[6/6] 完成", flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 1 if api_failed else 0


def build_parser() -> argparse.ArgumentParser:
    """定义本机 MVP 命令行参数。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--es-url", default=DEFAULT_ES_URL)
    parser.add_argument("--products-json", default="", help="使用本机浏览器采集的商品 JSON，跳过 Elasticsearch")
    parser.add_argument("--skip-images", action="store_true", help="仅生成图片提示词，不调用真实生图 API")
    return parser


if __name__ == "__main__":
    try:
        raise SystemExit(run(build_parser().parse_args()))
    except Exception as error:
        print(f"FATAL: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
