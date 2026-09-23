"""淘宝 Playwright 商品采集适配器。

该模块只包含淘宝页面解析、门禁审计和候选结构转换。浏览器 Profile 的启动与
互斥由 ``taobao_browser`` 管理，避免淘宝的运行参数影响 Amazon 采集链路。
"""

from __future__ import annotations

import os
import random
import re
import time
from datetime import datetime
from enum import StrEnum
from urllib.parse import quote_plus
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from app.product_sources.contracts import (
    CollectionOperation,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
)
from app.product_sources.taobao_browser import (
    _storage_state_path,
    taobao_authentication_mode,
    taobao_browser_context,
)


def _clean_text(value: Any) -> str:
    """压缩网页空白，保证统一商品记录可直接进入既有筛选逻辑。"""

    return re.sub(r"\s+", " ", str(value or "")).strip()


def _compact_number(value: Any) -> int:
    """解析淘宝搜索页中常见的销量/评价紧凑数字。"""

    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([万千KMB]?)", _clean_text(value).replace(",", ""), re.I)
    if not match:
        return 0
    multiplier = {"": 1, "千": 1_000, "万": 10_000, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return int(float(match.group(1)) * multiplier.get(match.group(2).upper(), 1))


def _item_id(url: str, fallback: str) -> str:
    """从商品链接提取稳定 ID，无法提取时使用页面卡片位置作为临时键。"""

    match = re.search(r"[?&]id=(\d+)", url)
    return match.group(1) if match else fallback


def _normalize_url(url: str) -> str:
    """补全淘宝相对链接并去掉跟踪参数，保留可打开的商详地址。"""

    value = _clean_text(url)
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith("/"):
        value = "https://item.taobao.com" + value
    return value


def _access_gate_markers(url: str, title: str, body_text: str, html: str = "") -> list[str]:
    """返回页面中可解释的访问门禁标记，供审计记录而不保存整页 HTML。"""

    # 普通淘宝导航经常包含“登录”“验证”字样，不能把整段正文中的单个词
    # 当作拦截证据；只有 URL/标题的挑战标记或正文中的完整提示才判定拦截。
    url_title = " ".join((url, title)).lower()
    body = _clean_text(body_text).lower()
    searchable_html = str(html or "").lower()
    markers: list[str] = []
    for marker in ("captcha", "challenge", "robot", "nc_login", "punish"):
        if marker in url_title:
            markers.append(f"url_or_title:{marker}")
    body_markers = (
        "请完成验证", "滑动验证", "安全验证", "验证码", "人机验证",
        "登录后查看", "访问被拒绝", "异常流量", "您访问的页面不存在",
    )
    markers.extend(f"body:{marker}" for marker in body_markers if marker in body)
    # 淘宝反爬脚本常把门禁只写入 HTML/iframe，正文和 URL 都没有 captcha 文本。
    for marker in ("action=captcha", "_____tmd_____", "x5sec", "secdev", "punish"):
        if marker in searchable_html:
            markers.append(f"html:{marker}")
    # 淘宝正常未登录页面也可能显示“亲，请登录”；只有和持续加载状态同时出现时才视为访问门槛。
    if "亲，请登录" in body and "加载中" in body:
        markers.append("body:login_loading")
    return list(dict.fromkeys(markers))


def _page_has_access_gate(url: str, title: str, body_text: str, html: str = "") -> bool:
    """根据 URL、标题、正文和内嵌 HTML 识别登录、验证码或机器人拦截页。"""

    return _has_strong_gate_marker(_access_gate_markers(url, title, body_text, html))


def _parse_search_page(page: Any, query: str, page_number: int) -> list[dict[str, Any]]:
    """解析淘宝搜索卡片，并兼容动态页面中没有旧类名的商品节点。

    淘宝搜索页是异步渲染的，旧实现只依赖 ``doubleCardWrapper`` 和 ``item``
    类名；类名变化或首屏尚未完成渲染时会静默得到零候选。这里同时扫描商品
    链接及其最近的祖先节点，并从多个可见文本属性兜底提取标题。
    """

    cards = page.locator("body").evaluate(
        """body => {
          const itemLink = /(?:item\\.taobao\\.com|detail\\.tmall\\.com)\\/item\\.htm|[?&]id=\\d+/i;
          const selector = "[data-item-id], [data-id], [class*='doubleCardWrapper'], [class*='item']";
          const roots = [...body.querySelectorAll(selector)];
          const anchors = [...body.querySelectorAll('a[href]')].filter(a => itemLink.test(a.href));
          const nodes = roots.length ? roots : anchors.map(anchor => anchor.parentElement || anchor);
          const output = [];
          const seen = new Set();
          const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
          const imageValue = img => img.src || img.dataset?.src || img.getAttribute('data-lazy-src') || img.getAttribute('data-original') || '';
          for (const node of nodes) {
            const link = node.matches?.('a[href]') && itemLink.test(node.href)
              ? node
              : node.querySelector?.('a[href]') && [...node.querySelectorAll('a[href]')].find(a => itemLink.test(a.href));
            if (!link || seen.has(link.href)) continue;
            seen.add(link.href);
            let card = node;
            // 动态列表的商品文本通常在链接的二至四层祖先节点中。
            for (let level = 0; level < 4 && card.parentElement; level += 1) {
              const text = clean(card.innerText);
              const imageCount = card.querySelectorAll?.('img').length || 0;
              if (text.length >= 8 || imageCount) break;
              card = card.parentElement;
            }
            const titleNode = card.querySelector?.('[class*="title"], [class*="Title"], h3, h4, [title], [aria-label]');
            const image = card.querySelector?.('img');
            const title = clean(
              link.getAttribute('title') || link.getAttribute('aria-label') ||
              titleNode?.getAttribute?.('title') || titleNode?.getAttribute?.('aria-label') ||
              titleNode?.textContent || link.textContent || image?.alt || ''
            );
            const images = [...(card.querySelectorAll?.('img') || [])].map(imageValue).filter(Boolean);
            const idMatch = link.href.match(/[?&]id=(\\d+)/i);
            output.push({
              id: card.getAttribute?.('data-item-id') || card.getAttribute?.('data-id') || idMatch?.[1] || '',
              href: link.href,
              title,
              text: clean(card.innerText).slice(0, 2000),
              images
            });
          }
          return output;
        }"""
    )
    results: list[dict[str, Any]] = []
    for index, card in enumerate(cards, 1):
        url = _normalize_url(str(card.get("href") or ""))
        identifier = _item_id(url, str(card.get("id") or f"taobao-{page_number}-{index}"))
        title = _clean_text(card.get("title"))
        text = _clean_text(card.get("text"))
        if not title or not url:
            continue
        images = list(dict.fromkeys(_clean_text(item) for item in card.get("images", []) if _clean_text(item)))
        sales = re.search(r"([0-9.]+\s*[万千KMB]?)\s*(?:人付款|人收货|销量|已售)", text, re.I)
        price = re.search(r"(?:¥|￥)\s*([0-9]+(?:\.[0-9]+)?)", text)
        results.append({
            "id": identifier,
            "parent_asin": "",
            "title": title,
            "url": url,
            "brand": "",
            "bought": sales.group(1) if sales else "",
            "rating": 0,
            "commentCount": _compact_number(sales.group(1)) if sales else 0,
            "pricing": price.group(0) if price else "",
            "availability": "",
            "bsr": "",
            "categories": [],
            "bullet_points": [],
            "description": "",
            "aplus_text": "",
            "attributes": {},
            "variants": [],
            "summary": text[:2000],
            "designExtension": {"design_pictures": images},
            "sponsored": False,
            "discoveries": [{"query": query, "page": page_number, "position": index}],
            "detail_status": "not_attempted",
            "scraped_at": datetime.now().astimezone().isoformat(),
        })
    return results


def _taobao_render_wait_ms() -> int:
    """读取淘宝异步列表的等待时间，避免 DOMContentLoaded 后立即误判零结果。"""

    try:
        return min(5000, max(0, int(os.environ.get("TAOBAO_RENDER_WAIT_MS", "1200"))))
    except (TypeError, ValueError):
        return 1200


def _parse_detail_page(page: Any) -> dict[str, Any]:
    """抽取淘宝商详页公开标题、价格、描述和商品图片。"""

    return page.evaluate(
        """() => {
          const text = selector => document.querySelector(selector)?.textContent?.replace(/\\s+/g, ' ').trim() || '';
          const images = [...document.querySelectorAll('meta[property="og:image"], img')]
            .map(node => node.getAttribute('content') || node.src || node.dataset.src || '')
            .filter(Boolean);
          return {
            title: text('meta[property="og:title"]') || text('h1') || document.title,
            price: text('[class*="price"], [class*="Price"]'),
            description: text('[class*="desc"], [id*="desc"], [class*="detail"]'),
            images: [...new Set(images)],
            text: document.body?.innerText || ''
          };
        }"""
    )


class TaobaoCollectionStatus(StrEnum):
    """淘宝采集审计的稳定顶层状态。"""

    SUCCESS = "SUCCESS"
    BLOCKED = "BLOCKED"
    ERROR = "ERROR"


class TaobaoCollectionError(RuntimeError):
    """淘宝采集无法形成业务结论时的基础异常。"""

    code = "TAOBAO_COLLECTION_ERROR"


class TaobaoAccessBlocked(TaobaoCollectionError):
    """淘宝页面被验证码、登录或风控门禁阻断。"""

    code = "TAOBAO_ACCESS_BLOCKED"


def ensure_taobao_search_succeeded(audit: dict[str, Any]) -> None:
    """阻止上层把门禁或采集异常误判为正常零结果。"""

    status = str(audit.get("status") or "")
    if status == TaobaoCollectionStatus.BLOCKED:
        blocked = int(audit.get("blocked_page_count") or 0)
        raise TaobaoAccessBlocked(
            f"淘宝搜索被访问验证门禁阻断（阻断页数：{blocked}），未获得可供文本及候选复核的商品；"
            "请通过 noVNC 检查登录状态与持久化 Profile"
        )
    if status == TaobaoCollectionStatus.ERROR:
        errors = int(audit.get("error_page_count") or 0)
        raise TaobaoCollectionError(
            f"淘宝搜索采集异常（异常页数：{errors}），当前无法判断是否存在同类商品"
        )


def _has_strong_gate_marker(markers: list[str]) -> bool:
    """区分明确挑战证据与正常页面也可能加载的安全脚本。"""

    weak_markers = {"html:x5sec", "html:secdev"}
    return any(marker not in weak_markers for marker in markers)


def _request_delay_seconds() -> float:
    """读取淘宝串行请求间隔，并在受控区间内加入轻微抖动。"""

    try:
        minimum = max(0, int(os.environ.get("TAOBAO_REQUEST_DELAY_MIN_MS", "800")))
        maximum = max(minimum, int(os.environ.get("TAOBAO_REQUEST_DELAY_MAX_MS", "1800")))
    except (TypeError, ValueError):
        minimum, maximum = 800, 1800
    return random.uniform(minimum, maximum) / 1000


def _search_audit_status(page_audits: list[dict[str, Any]], expected_pages: int) -> TaobaoCollectionStatus:
    """根据每页审计聚合搜索状态，门禁优先于普通网络异常。"""

    statuses = {str(item.get("status") or "") for item in page_audits}
    if "access_gate" in statuses:
        return TaobaoCollectionStatus.BLOCKED
    if "error" in statuses or "timeout" in statuses or len(page_audits) != expected_pages:
        return TaobaoCollectionStatus.ERROR
    return TaobaoCollectionStatus.SUCCESS


class TaobaoPlaywrightAdapter:
    """淘宝搜索与商详页适配器，输出与 Amazon 采集器兼容的原始记录。"""

    kind = ProductSourceKind.TAOBAO
    search_url = "https://s.taobao.com/search"

    def normalize_image_url(self, url: str) -> str:
        """移除淘宝 CDN 尺寸后缀，优先下载原始详情图。"""

        value = _normalize_url(url)
        value = re.sub(r"_\d+x\d+(?=\.(?:jpg|jpeg|png|webp)(?:\?|$))", "", value, flags=re.I)
        value = re.sub(r"_\d+x\d+\.[^/?]+(?=\?|$)", "", value, flags=re.I)
        return value

    def collect_candidates(self, request: ProductSearchRequest) -> ProductCollectionResult:
        """用 Playwright 采集淘宝搜索页，并记录 CAPTCHA/登录页而不绕过。"""

        started = datetime.now().astimezone()
        records: dict[str, dict[str, Any]] = {}
        issues: list[dict[str, Any]] = []
        page_audits: list[dict[str, Any]] = []
        expected_pages = len(request.queries) * request.pages
        render_wait_ms = _taobao_render_wait_ms()
        stop_after_gate = False
        request.output_dir.mkdir(parents=True, exist_ok=True)
        try:
            with sync_playwright() as playwright:
                with taobao_browser_context(playwright, headed=request.headed) as context:
                    page = context.new_page()
                    for query in request.queries:
                        for page_number in range(1, request.pages + 1):
                            url = f"{self.search_url}?q={quote_plus(query)}&search_type=item&page={page_number}"
                            try:
                                response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                                # 搜索结果由脚本异步注入；固定上限等待比 networkidle 更稳定。
                                if render_wait_ms:
                                    page.wait_for_timeout(render_wait_ms)
                                title = _clean_text(page.title())
                                body_text = _clean_text(page.locator("body").inner_text())
                                try:
                                    html = page.content()
                                except Exception:
                                    html = ""
                                frame_urls = [frame.url for frame in page.frames if frame.url]
                                probe_url = " ".join([page.url, *frame_urls])
                                gate_markers = _access_gate_markers(probe_url, title, body_text, html)
                                http_status = int(response.status) if response else None
                                strong_gate = http_status in {403, 429} or _has_strong_gate_marker(gate_markers)
                                found = [] if strong_gate else _parse_search_page(page, query, page_number)
                                combined_gate = bool(gate_markers and not found)
                                if strong_gate or combined_gate:
                                    issues.append({
                                        "stage": "search", "query": query, "page": page_number,
                                        "issue": "captcha_or_login_page", "markers": gate_markers,
                                        "http_status": http_status,
                                    })
                                    page_audits.append({
                                        "query": query, "page": page_number, "url": page.url,
                                        "title": title, "body_excerpt": body_text[:240],
                                        "http_status": http_status, "frame_urls": frame_urls[:10],
                                        "parsed_count": 0, "status": "access_gate",
                                        "gate_markers": gate_markers,
                                    })
                                    stop_after_gate = True
                                    break
                                page_audits.append({
                                    "query": query, "page": page_number, "url": page.url,
                                    "title": title, "body_excerpt": body_text[:240],
                                    "http_status": http_status, "frame_urls": frame_urls[:10],
                                    "parsed_count": len(found),
                                    "status": "ok" if found else "no_products",
                                    "risk_markers": gate_markers,
                                })
                                if not found:
                                    # 只有已通过门禁探针的页面才能记录为正常零结果。
                                    issues.append({
                                        "stage": "search", "query": query,
                                        "page": page_number, "issue": "no_products",
                                    })
                                for item in found:
                                    existing = records.get(str(item["id"]))
                                    if existing:
                                        existing["discoveries"].extend(item["discoveries"])
                                        existing["designExtension"]["design_pictures"] = list(dict.fromkeys(
                                            existing["designExtension"].get("design_pictures", [])
                                            + item["designExtension"].get("design_pictures", [])
                                        ))
                                    else:
                                        records[str(item["id"])] = item
                            except PlaywrightTimeoutError:
                                issues.append({
                                    "stage": "search", "query": query,
                                    "page": page_number, "issue": "timeout",
                                })
                                page_audits.append({
                                    "query": query, "page": page_number, "url": page.url,
                                    "parsed_count": 0, "status": "timeout",
                                })
                            except Exception as error:
                                issues.append({
                                    "stage": "search", "query": query, "page": page_number,
                                    "issue": str(error)[:500],
                                })
                                page_audits.append({
                                    "query": query, "page": page_number,
                                    "url": getattr(page, "url", url),
                                    "parsed_count": 0, "status": "error",
                                    "error": type(error).__name__,
                                })
                            if not stop_after_gate:
                                time.sleep(_request_delay_seconds())
                        if stop_after_gate:
                            break
        except Exception as error:
            issues.append({"stage": "browser", "issue": str(error)[:500]})
        status = _search_audit_status(page_audits, expected_pages)
        audit = {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().astimezone().isoformat(),
            "queries": list(request.queries),
            "pages": request.pages,
            "status": status.value,
            "authentication": taobao_authentication_mode(),
            "render_wait_ms": render_wait_ms,
            "expected_page_count": expected_pages,
            "attempted_page_count": len(page_audits),
            "successful_page_count": sum(
                item.get("status") in {"ok", "no_products"} for item in page_audits
            ),
            "blocked_page_count": sum(item.get("status") == "access_gate" for item in page_audits),
            "error_page_count": sum(item.get("status") in {"timeout", "error"} for item in page_audits),
            "parsed_count": sum(int(item.get("parsed_count") or 0) for item in page_audits),
            "page_audits": page_audits,
            "issue_count": len(issues),
            "issues": issues,
        }
        return ProductCollectionResult(self.kind, CollectionOperation.SEARCH, list(records.values()), audit)

    def enrich_details(self, request: ProductDetailRequest) -> ProductCollectionResult:
        """用同一浏览器会话补全候选商品详情和图片，数量受 limit 约束。"""

        started = datetime.now().astimezone()
        records = [dict(item) for item in request.records[:request.limit]]
        issues: list[dict[str, Any]] = []
        detail_audits: list[dict[str, Any]] = []
        render_wait_ms = _taobao_render_wait_ms()
        try:
            with sync_playwright() as playwright:
                with taobao_browser_context(playwright, headed=request.headed) as context:
                    page = context.new_page()
                    for record in records:
                        identifier = str(record.get("id") or record.get("asin") or "")
                        try:
                            response = page.goto(
                                str(record.get("url") or ""),
                                wait_until="domcontentloaded", timeout=45_000,
                            )
                            if render_wait_ms:
                                page.wait_for_timeout(render_wait_ms)
                            detail_title = _clean_text(page.title())
                            detail_body = _clean_text(page.locator("body").inner_text())
                            try:
                                detail_html = page.content()
                            except Exception:
                                detail_html = ""
                            frame_urls = [frame.url for frame in page.frames if frame.url]
                            gate_markers = _access_gate_markers(
                                " ".join([page.url, *frame_urls]), detail_title,
                                detail_body, detail_html,
                            )
                            http_status = int(response.status) if response else None
                            if http_status in {403, 429} or _has_strong_gate_marker(gate_markers):
                                record["detail_status"] = "captcha_or_login_page"
                                issues.append({
                                    "stage": "detail", "id": identifier,
                                    "issue": "captcha_or_login_page", "markers": gate_markers,
                                })
                                detail_audits.append({
                                    "id": identifier, "status": "access_gate",
                                    "http_status": http_status, "gate_markers": gate_markers,
                                })
                                continue
                            data = _parse_detail_page(page)
                            record["title"] = _clean_text(data.get("title")) or record.get("title", "")
                            record["description"] = _clean_text(data.get("description"))
                            record["summary"] = record["description"] or record.get("summary", "")
                            record["pricing"] = _clean_text(data.get("price")) or record.get("pricing", "")
                            pictures = [self.normalize_image_url(item) for item in data.get("images", []) if item]
                            if pictures:
                                record["designExtension"] = {
                                    "design_pictures": list(dict.fromkeys(pictures))[:20]
                                }
                            record["detail_status"] = "success"
                            detail_audits.append({"id": identifier, "status": "success"})
                        except PlaywrightTimeoutError:
                            record["detail_status"] = "timeout"
                            issues.append({"stage": "detail", "id": identifier, "issue": "timeout"})
                            detail_audits.append({"id": identifier, "status": "timeout"})
                        except Exception as error:
                            record["detail_status"] = "error"
                            issues.append({
                                "stage": "detail", "id": identifier,
                                "issue": str(error)[:500],
                            })
                            detail_audits.append({
                                "id": identifier, "status": "error",
                                "error": type(error).__name__,
                            })
        except Exception as error:
            issues.append({"stage": "browser", "issue": str(error)[:500]})
        if any(item.get("status") == "access_gate" for item in detail_audits):
            status = TaobaoCollectionStatus.BLOCKED
        elif (
            any(item.get("status") in {"timeout", "error"} for item in detail_audits)
            or len(detail_audits) != len(records)
        ):
            status = TaobaoCollectionStatus.ERROR
        else:
            status = TaobaoCollectionStatus.SUCCESS
        audit = {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().astimezone().isoformat(),
            "status": status.value,
            "detail_requested": request.limit,
            "detail_attempted": len(records),
            "detail_succeeded": sum(item.get("detail_status") == "success" for item in records),
            "detail_audits": detail_audits,
            "render_wait_ms": render_wait_ms,
            "authentication": taobao_authentication_mode(),
            "issue_count": len(issues),
            "issues": issues,
        }
        return ProductCollectionResult(self.kind, CollectionOperation.DETAIL, records, audit)
