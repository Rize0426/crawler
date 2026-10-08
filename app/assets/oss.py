"""校验图片，并使用内容哈希对象名上传到阿里云 OSS。"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from PIL import Image

def _endpoint(value: str) -> str:
    """规范化 OSS Endpoint，并在缺失时补充 HTTPS 协议。"""

    endpoint = value.strip().rstrip("/")
    return endpoint if endpoint.startswith(("http://", "https://")) else f"https://{endpoint}"


def _safe_segment(value: str, fallback: str) -> str:
    """把业务标识转换为安全且稳定的 OSS 路径段。"""

    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-.")
    return cleaned or fallback


def validate_image(path: Path) -> dict[str, Any]:
    """验证本地文件可解码为图片，并返回基础元数据。"""

    if not path.is_file():
        raise FileNotFoundError(f"Image does not exist: {path}")
    with Image.open(path) as image:
        image.verify()
    with Image.open(path) as image:
        width, height = image.size
        image_format = image.format or path.suffix.lstrip(".").upper()
    if width <= 0 or height <= 0:
        raise ValueError(f"Image has invalid dimensions: {path}")
    return {"width": width, "height": height, "format": image_format}


def sha256_file(path: Path) -> str:
    """分块计算文件哈希，用于生成确定且幂等的对象名。"""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def public_url_reachable(url: str, timeout: int = 15) -> tuple[bool, int | None, str]:
    """检查最终图片 URL 是否允许匿名客户端访问。"""

    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="HEAD")
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            return 200 <= status < 400, status, ""
    except HTTPError as error:
        return False, error.code, f"HTTP {error.code}"
    except (URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", str(error))
        return False, None, str(reason)[:300]


def aggregate_uploaded_images(
    input_assets: list[dict[str, Any]],
    generated_assets: list[dict[str, Any]],
) -> dict[str, Any]:
    """聚合全部已上传图片，去重并把白底主图置于首位。"""

    excluded_roles = {"sku", "spec_1_image", "spec_2_image", "spec_3_image", "style_reference"}
    candidates = [
        item for item in [*input_assets, *generated_assets]
        if item.get("ok") and item.get("public_url") and item.get("role") not in excluded_roles
    ]
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        key = str(item.get("public_url") or item.get("sha256") or item.get("local_path") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    # 白底标记优先于角色名：视觉分类偶尔会把白底商品图标成 detail/other，
    # 但它仍应作为详情图和轮播图的首张主图。风格参考图不参与主图竞争。
    white_candidates = [
        item for item in unique
        if item.get("white_background") and item.get("role") != "style_reference"
    ]
    white_main = next((item for item in white_candidates if item.get("role") == "main"), None)
    white_main = white_main or (white_candidates[0] if white_candidates else None)
    if white_main is None:
        white_main = next((
            item for item in input_assets
            if item.get("ok") and item.get("public_url") and item.get("role") not in excluded_roles
        ), None)
    ordered = [item for item in unique if item is not white_main]
    if white_main is not None:
        ordered.insert(0, white_main)
    urls = [str(item["public_url"]) for item in ordered]
    return {
        "main": str(white_main.get("public_url")) if white_main else "",
        "urls": urls,
        "detail_images": urls,
        "banner_images": urls,
        "count": len(urls),
    }


class OssAssetStore:
    """最小化 OSS 适配器，返回信息中不会包含凭证。"""

    def __init__(self, config: dict[str, str]) -> None:
        """使用已经预检的环境配置创建 Bucket 客户端。"""

        try:
            import oss2
        except ImportError as error:
            raise RuntimeError("The oss2 package is not installed; run install.bat") from error

        self._oss2 = oss2
        self.endpoint = _endpoint(config["OSS_ENDPOINT"])
        self.bucket_name = config["OSS_BUCKET_NAME"].strip()
        self.prefix = config.get("OSS_OBJECT_PREFIX", "products").strip("/ ") or "products"
        self.public_base_url = config.get("OSS_PUBLIC_BASE_URL", "").strip().rstrip("/")
        self.object_acl = config.get("OSS_OBJECT_ACL", "").strip()
        auth = oss2.Auth(config["OSS_ACCESS_KEY_ID"].strip(), config["OSS_ACCESS_KEY_SECRET"].strip())
        self.bucket = oss2.Bucket(auth, self.endpoint, self.bucket_name)

    def public_url(self, object_key: str) -> str:
        """构建下游导入模板所需的长期图片 URL。"""

        if self.public_base_url:
            return f"{self.public_base_url}/{quote(object_key, safe='/')}"
        endpoint_host = self.endpoint.split("://", 1)[-1]
        return f"https://{self.bucket_name}.{endpoint_host}/{quote(object_key, safe='/')}"

    def upload(self, path: Path, *, product_id: str = "", role: str = "asset") -> dict[str, Any]:
        """幂等上传一张已校验图片，并返回脱敏的上传和访问结果。"""

        path = path.resolve()
        image_info = validate_image(path)
        digest = sha256_file(path)
        suffix = path.suffix.lower() if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} else ".jpg"
        product_segment = _safe_segment(product_id, "unassigned")
        role_segment = _safe_segment(role, "asset")
        object_key = f"{self.prefix}/{product_segment}/{role_segment}/{digest}{suffix}"
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        existed = bool(self.bucket.object_exists(object_key))
        request_id = ""
        etag = ""
        if not existed:
            result = self.bucket.put_object_from_file(
                object_key,
                str(path),
                headers={"Content-Type": content_type, "Cache-Control": "public, max-age=31536000, immutable"},
            )
            request_id = getattr(result, "request_id", "") or ""
            etag = getattr(result, "etag", "") or ""
            if self.object_acl:
                allowed = {"private", "public-read", "public-read-write"}
                if self.object_acl not in allowed:
                    raise ValueError(f"Unsupported OSS_OBJECT_ACL: {self.object_acl}")
                self.bucket.put_object_acl(object_key, self.object_acl)
        url = self.public_url(object_key)
        reachable, status, access_error = public_url_reachable(url)
        return {
            "ok": True,
            "local_path": str(path),
            "object_key": object_key,
            "sha256": digest,
            "content_type": content_type,
            "width": image_info["width"],
            "height": image_info["height"],
            "existed": existed,
            "request_id": request_id,
            "etag": etag,
            "public_url": url,
            "public_reachable": reachable,
            "public_status": status,
            "public_error": access_error,
        }


def upload_pipeline_assets(
    config: dict[str, str],
    seed_image: Path,
    image_results: list[dict[str, Any]],
    *,
    product_id: str = "",
    input_assets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """上传已编排的输入图片和成功生成的详情图。"""

    store = OssAssetStore(config)
    issues: list[dict[str, str]] = []
    uploaded_inputs: list[dict[str, Any]] = []
    uploaded_all_inputs: list[dict[str, Any]] = []
    if input_assets:
        for item in sorted(input_assets, key=lambda value: int(value.get("position") or 0)):
            path = Path(str(item["path"]))
            role = str(item.get("role") or "other")
            # 除明确排除的风格参考图外，所有用户原图都上传并进入统一图片集合。
            if role == "style_reference":
                continue
            try:
                uploaded = store.upload(path, product_id=product_id, role=role)
                uploaded.update({
                    "role": role, "sku_id": item.get("sku_id"),
                    "sku_labels": list(item.get("sku_labels") or []),
                    "position": item.get("position", 0),
                    "white_background": bool(item.get("white_background")),
                })
                uploaded_all_inputs.append(uploaded)
                # 保持旧调用方的稳定角色视图；全量集合通过 all_input_assets 暴露。
                if role in {
                    "main", "sku", "spec_1_image", "spec_2_image", "spec_3_image", "detail",
                }:
                    uploaded_inputs.append(uploaded)
            except Exception as error:
                failed = {
                    "ok": False, "local_path": str(path.resolve()), "role": role,
                    "sku_id": item.get("sku_id"), "position": item.get("position", 0),
                    "sku_labels": list(item.get("sku_labels") or []),
                    "error": str(error)[:500],
                }
                uploaded_all_inputs.append(failed)
                if role in {
                    "main", "sku", "spec_1_image", "spec_2_image", "spec_3_image", "detail",
                }:
                    uploaded_inputs.append(failed)
                issues.append({"asset": role, "error": str(error)[:500]})
        main = next((item for item in uploaded_all_inputs if item.get("role") == "main"), None)
        if main is None:
            # 历史快照可能缺少角色标记，仍上传种子图并作为主图候选。
            try:
                main = store.upload(seed_image, product_id=product_id, role="main")
                main["white_background"] = False
                uploaded_all_inputs.insert(0, main)
                uploaded_inputs.insert(0, main)
            except Exception as error:
                main = {"ok": False, "error": "Main image is unavailable"}
                issues.append({"asset": "main", "error": str(error)[:500]})
    else:
        try:
            main = store.upload(seed_image, product_id=product_id, role="main")
        except Exception as error:
            main = {"ok": False, "local_path": str(seed_image.resolve()), "error": str(error)[:500]}
            issues.append({"asset": "main", "error": str(error)[:500]})

    details: list[dict[str, Any]] = []
    for item in image_results:
        if not item.get("ok") or not item.get("output"):
            details.append({"ok": False, "slot": item.get("slot", ""), "skipped": True, "error": "Generated image is unavailable"})
            continue
        try:
            uploaded = store.upload(
                Path(item["output"]), product_id=product_id, role=str(item.get("slot") or "detail")
            )
            uploaded["slot"] = item.get("slot", "")
            details.append(uploaded)
        except Exception as error:
            failed = {"ok": False, "slot": item.get("slot", ""), "local_path": item.get("output", ""), "error": str(error)[:500]}
            details.append(failed)
            issues.append({"asset": str(item.get("slot") or "detail"), "error": str(error)[:500]})
    all_inputs = uploaded_all_inputs if input_assets else [main]
    all_assets = [*all_inputs, *details]
    aggregation = aggregate_uploaded_images(all_inputs, details)
    return {
        "configured": True,
        "main": main,
        "input_assets": uploaded_inputs,
        "all_input_assets": uploaded_all_inputs,
        "details": details,
        "upload_complete": bool(all_assets) and all(item.get("ok") for item in all_assets),
        "public_access_complete": bool(all_assets) and all(item.get("ok") and item.get("public_reachable") for item in all_assets),
        "image_urls": aggregation["urls"],
        "detail_images": aggregation["detail_images"],
        "banner_images": aggregation["banner_images"],
        "aggregated_main": aggregation["main"],
        "issues": issues,
    }
