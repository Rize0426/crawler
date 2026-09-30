"""淘宝 Playwright 商品采集适配器。

该模块只包含淘宝页面解析、门禁审计和候选结构转换。浏览器 Profile 的启动与
互斥由 ``taobao_browser`` 管理，避免淘宝的运行参数影响 Amazon 采集链路。
"""

from __future__ import annotations

import os
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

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


def _canonical_detail_url(record: dict[str, Any]) -> str:
    """构造不带搜索/实验追踪参数的淘宝商品详情 URL。"""

    url = _clean_text(record.get("url"))
    identifier = _clean_text(record.get("id") or record.get("asin"))
    if not identifier.isdigit():
        identifier = _item_id(url, "")
    if not identifier.isdigit():
        return url
    host = (urlsplit(url).hostname or "item.taobao.com").lower()
    if host not in {"item.taobao.com", "detail.tmall.com"}:
        return url
    return f"https://{host}/item.htm?id={identifier}"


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


def _load_lazy_detail_content(page: Any) -> None:
    """逐屏加载已通过门禁检查的商品详情图文，不触发额外页面导航。"""

    for _ in range(8):
        page.mouse.wheel(0, 900)
        page.wait_for_timeout(600)


def _parse_detail_page(page: Any) -> dict[str, Any]:
    """抽取淘宝商详页公开标题、价格、描述和同商品图片。"""

    return page.evaluate(
        """() => {
          const text = selector => document.querySelector(selector)?.textContent?.replace(/\\s+/g, ' ').trim() || '';
          const images = [];
          const seen = new Set();
          const addImage = value => {
            for (const part of String(value || '').split(',')) {
              let url = part.trim().replace(/\\s+\\d+(?:\\.\\d+)?[wx]$/i, '');
              if (!url || url.startsWith('data:') || url.startsWith('blob:')) continue;
              url = url.replace(/\\\\\\//g, '/');
              if (url.startsWith('//')) url = `https:${url}`;
              if (!/^https?:\\/\\//i.test(url) || seen.has(url)) continue;
              seen.add(url);
              images.push(url);
            }
          };
          const addNodeImages = node => {
            for (const attribute of [
              'content', 'href', 'src', 'srcset', 'data-src', 'data-srcset',
              'data-lazy-src', 'data-original', 'data-ks-lazyload', 'data-img', 'data-url'
            ]) addImage(node.getAttribute?.(attribute));
            addImage(node.currentSrc);
          };

          // OpenGraph、预加载资源和商品图库都属于当前详情页主体；不扫描推荐区的全部图片。
          document.querySelectorAll(
            'meta[property="og:image"], meta[name="twitter:image"], link[rel="image_src"], ' +
            'link[rel="preload"][as="image"], ' +
            '#J_ImgBooth, #J_UlThumb img, [class*="gallery" i] img, ' +
            '[class*="mainPic" i] img, [class*="preview" i] img, ' +
            '[data-spm*="gallery"] img'
          ).forEach(addNodeImages);

          // 图文详情通常延迟加载；仅扫描当前商品详情容器，避开全页推荐商品。
          document.querySelectorAll(
            '#description img, #J_DivItemDesc img, #J_DetailDesc img, ' +
            '#detail .detail-content img, [class*="itemDesc" i] img, ' +
            '[data-spm*="description"] img'
          ).forEach(addNodeImages);

          // 结构化 Product 数据常在首屏 HTML 内，可在不触发额外导航的情况下补到图库 URL。
          const visitProductJson = value => {
            if (!value || typeof value !== 'object') return;
            if (Array.isArray(value)) {
              value.forEach(visitProductJson);
              return;
            }
            const type = value['@type'];
            const isProduct = type === 'Product' || (Array.isArray(type) && type.includes('Product'));
            if (isProduct) {
              const productImages = value.image;
              if (Array.isArray(productImages)) productImages.forEach(addImage);
              else if (productImages && typeof productImages === 'object') addImage(productImages.url || productImages.contentUrl);
              else addImage(productImages);
            }
            if (value['@graph']) visitProductJson(value['@graph']);
          };
          document.querySelectorAll('script[type="application/ld+json"]').forEach(node => {
            try { visitProductJson(JSON.parse(node.textContent || '')); } catch (_) {}
          });
          return {
            title: document.querySelector('meta[property="og:title"]')?.content || text('h1') || document.title,
            price: text('[class*="price"], [class*="Price"]'),
            description: text('[class*="desc"], [id*="desc"], [class*="detail"]'),
            images,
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


class _TaobaoRiskPause(RuntimeError):
    """表示持久 Profile 正处于保护冷却或滚动预算暂停期。"""

    def __init__(
        self, reason: str, remaining_seconds: int, state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.remaining_seconds = max(0, int(remaining_seconds))
        self.state = dict(state or {})

    def audit_fields(self) -> dict[str, Any]:
        """返回不包含请求明细和 Cookie 的冷却审计摘要。"""

        return {
            "reason": self.reason,
            "remaining_seconds": self.remaining_seconds,
            "next_allowed_at": self.state.get("next_allowed_at", ""),
            "request_count_in_window": len(self.state.get("request_timestamps", [])),
            "consecutive_blocks": int(self.state.get("consecutive_blocks") or 0),
        }


class _TaobaoRiskStateError(RuntimeError):
    """风控状态不可可靠读写时停止导航，避免保护逻辑失效。"""


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """读取非负整数配置，非法值回退到保守默认值。"""

    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return max(minimum, default)


def _risk_state_path(profile_dir: Path | None) -> Path | None:
    """返回跨任务风控状态文件；持久 Profile 模式默认与登录态同卷保存。"""

    configured = os.environ.get("TAOBAO_RISK_STATE_FILE", "").strip()
    if configured:
        path = Path(configured).expanduser().resolve()
    elif profile_dir:
        path = profile_dir / ".crawler-risk-state.json"
    else:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _parse_risk_timestamp(value: Any) -> datetime | None:
    """解析风控状态中的 ISO 时间，并统一转换为 UTC。"""

    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _load_risk_state(path: Path | None) -> dict[str, Any]:
    """读取持久风控状态；损坏文件采用失败关闭，避免无保护继续访问。"""

    if not path or not path.is_file():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise _TaobaoRiskStateError(f"淘宝风控状态文件无法读取：{path}") from error
    if not isinstance(state, dict):
        raise _TaobaoRiskStateError(f"淘宝风控状态文件格式无效：{path}")
    return state


def _write_risk_state(path: Path | None, state: dict[str, Any]) -> None:
    """原子写回风控状态，防止容器中断留下半个 JSON 文件。"""

    if not path:
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError as error:
        raise _TaobaoRiskStateError(f"淘宝风控状态文件无法写入：{path}") from error


def _prune_request_timestamps(state: dict[str, Any], now: datetime) -> list[str]:
    """仅保留滚动预算窗口内的请求时间，并丢弃非法值。"""

    window = _env_int("TAOBAO_REQUEST_BUDGET_WINDOW_SECONDS", 3600, minimum=60)
    cutoff = now - timedelta(seconds=window)
    retained: list[str] = []
    for value in state.get("request_timestamps", []):
        parsed = _parse_risk_timestamp(value)
        if parsed and parsed >= cutoff:
            retained.append(parsed.isoformat())
    state["request_timestamps"] = retained
    return retained


def _active_risk_pause(state: dict[str, Any], now: datetime) -> _TaobaoRiskPause | None:
    """根据 next_allowed_at 判断当前是否仍需停止淘宝访问。"""

    next_allowed = _parse_risk_timestamp(state.get("next_allowed_at"))
    if not next_allowed or next_allowed <= now:
        return None
    remaining = int((next_allowed - now).total_seconds()) + 1
    return _TaobaoRiskPause(
        str(state.get("pause_reason") or "risk_cooldown_active"), remaining, state,
    )


def _set_budget_pause(
    path: Path | None, state: dict[str, Any], now: datetime,
) -> _TaobaoRiskPause:
    """滚动请求预算耗尽时写入短冷却，避免下一任务紧贴继续访问。"""

    cooldown = _env_int("TAOBAO_REQUEST_BUDGET_COOLDOWN_SECONDS", 1800, minimum=60)
    state.update({
        "pause_reason": "request_budget_exhausted",
        "next_allowed_at": (now + timedelta(seconds=cooldown)).isoformat(),
        "last_budget_pause_at": now.isoformat(),
    })
    _write_risk_state(path, state)
    return _TaobaoRiskPause("request_budget_exhausted", cooldown, state)


def _check_risk_before_launch(profile_dir: Path | None) -> None:
    """在 Profile 锁内、Chromium 启动前检查跨任务冷却和滚动预算。"""

    path = _risk_state_path(profile_dir)
    if not path:
        return
    if profile_dir is None:
        raise _TaobaoRiskStateError("共享淘宝风控状态需要配置持久 Profile 与文件锁")
    now = datetime.now(timezone.utc)
    state = _load_risk_state(path)
    _prune_request_timestamps(state, now)
    pause = _active_risk_pause(state, now)
    if pause:
        _write_risk_state(path, state)
        raise pause
    maximum = _env_int("TAOBAO_REQUEST_BUDGET_MAX", 10, minimum=1)
    if len(state["request_timestamps"]) >= maximum:
        raise _set_budget_pause(path, state, now)
    _write_risk_state(path, state)


def _reserve_navigation(profile_dir: Path | None, stage: str) -> dict[str, Any]:
    """在真正导航前占用一次滚动预算，搜索和详情共用同一计数器。"""

    path = _risk_state_path(profile_dir)
    if not path:
        return {"enabled": False}
    now = datetime.now(timezone.utc)
    state = _load_risk_state(path)
    timestamps = _prune_request_timestamps(state, now)
    pause = _active_risk_pause(state, now)
    if pause:
        raise pause
    maximum = _env_int("TAOBAO_REQUEST_BUDGET_MAX", 10, minimum=1)
    if len(timestamps) >= maximum:
        raise _set_budget_pause(path, state, now)
    # 导航间隔写入持久状态，使相邻任务也必须遵守同一节奏。
    next_request_at = _parse_risk_timestamp(state.get("next_request_at"))
    waited_seconds = 0.0
    if next_request_at and next_request_at > now:
        waited_seconds = max(0.0, (next_request_at - now).total_seconds())
        time.sleep(waited_seconds)
        now = datetime.now(timezone.utc)
        timestamps = _prune_request_timestamps(state, now)
    if len(timestamps) >= maximum:
        raise _set_budget_pause(path, state, now)
    timestamps.append(now.isoformat())
    delay_seconds = _request_delay_seconds(
        risk_markers=list(state.get("last_risk_markers") or []),
    )
    state.update({
        "request_timestamps": timestamps,
        "last_request_at": now.isoformat(),
        "last_request_stage": stage,
        "last_request_delay_seconds": round(delay_seconds, 3),
        "next_request_at": (now + timedelta(seconds=delay_seconds)).isoformat(),
    })
    _write_risk_state(path, state)
    return {
        "enabled": True,
        "request_count_in_window": len(timestamps),
        "request_budget_max": maximum,
        "waited_seconds": round(waited_seconds, 3),
        "next_request_at": state["next_request_at"],
    }


def _record_navigation_markers(
    profile_dir: Path | None, markers: list[str],
) -> None:
    """在页面完成后保存风险信号，并从完成时刻重新计算下一次导航时间。"""

    path = _risk_state_path(profile_dir)
    if not path:
        return
    state = _load_risk_state(path)
    unique_markers = list(dict.fromkeys(markers))[:20]
    state["last_risk_markers"] = unique_markers
    now = datetime.now(timezone.utc)
    delay_seconds = _request_delay_seconds(risk_markers=unique_markers)
    completed_next = now + timedelta(seconds=delay_seconds)
    current_next = _parse_risk_timestamp(state.get("next_request_at"))
    if not current_next or completed_next > current_next:
        state["next_request_at"] = completed_next.isoformat()
        state["last_request_delay_seconds"] = round(delay_seconds, 3)
    _write_risk_state(path, state)


def _record_access_gate(
    profile_dir: Path | None, *, stage: str, markers: list[str],
) -> dict[str, Any]:
    """门禁命中后按连续次数指数延长冷却，并仅保存脱敏标记。"""

    path = _risk_state_path(profile_dir)
    if not path:
        return {}
    now = datetime.now(timezone.utc)
    state = _load_risk_state(path)
    _prune_request_timestamps(state, now)
    blocks = int(state.get("consecutive_blocks") or 0) + 1
    base = _env_int("TAOBAO_GATE_COOLDOWN_BASE_SECONDS", 3600, minimum=60)
    maximum = _env_int("TAOBAO_GATE_COOLDOWN_MAX_SECONDS", 21600, minimum=base)
    cooldown = min(maximum, base * (2 ** min(blocks - 1, 10)))
    state.update({
        "consecutive_blocks": blocks,
        "pause_reason": "risk_cooldown_active",
        "next_allowed_at": (now + timedelta(seconds=cooldown)).isoformat(),
        "last_blocked_at": now.isoformat(),
        "last_blocked_stage": stage,
        "last_gate_markers": list(dict.fromkeys(markers))[:20],
    })
    _write_risk_state(path, state)
    return {
        "cooldown_seconds": cooldown,
        "next_allowed_at": state["next_allowed_at"],
        "consecutive_blocks": blocks,
    }


def _record_healthy_completion(profile_dir: Path | None, stage: str) -> None:
    """一次无门禁完成后清除连续阻断计数，但保留滚动请求预算。"""

    path = _risk_state_path(profile_dir)
    if not path:
        return
    now = datetime.now(timezone.utc)
    state = _load_risk_state(path)
    _prune_request_timestamps(state, now)
    state.update({
        "consecutive_blocks": 0,
        "last_success_at": now.isoformat(),
        "last_success_stage": stage,
    })
    state.pop("next_allowed_at", None)
    state.pop("pause_reason", None)
    _write_risk_state(path, state)


def ensure_taobao_search_succeeded(audit: dict[str, Any]) -> None:
    """阻止上层把门禁或采集异常误判为正常零结果。"""

    status = str(audit.get("status") or "")
    if status == TaobaoCollectionStatus.BLOCKED:
        stop_reason = str(audit.get("stop_reason") or "")
        risk_guard = dict(audit.get("risk_guard") or {})
        if stop_reason in {"risk_cooldown_active", "request_budget_exhausted"}:
            remaining = int(risk_guard.get("remaining_seconds") or 0)
            raise TaobaoAccessBlocked(
                f"淘宝采集保护机制已暂停新的页面访问，剩余冷却约 {remaining} 秒；"
                "请等待冷却完成，不要立即重启或重复提交相同任务"
            )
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
    weak_markers = {
        "html:x5sec",
        "html:secdev",
        "html:_____tmd_____",
    }
    return any(marker not in weak_markers for marker in markers)


def _request_delay_seconds(*, risk_markers: list[str] | None = None) -> float:
    """读取淘宝串行请求间隔；出现弱风险标记时自动扩大等待时间。"""

    try:
        minimum = max(0, int(os.environ.get("TAOBAO_REQUEST_DELAY_MIN_MS", "5000")))
        maximum = max(minimum, int(os.environ.get("TAOBAO_REQUEST_DELAY_MAX_MS", "12000")))
    except (TypeError, ValueError):
        minimum, maximum = 5000, 12000
    markers = set(risk_markers or [])
    if "html:x5sec" in markers:
        multiplier = _env_int("TAOBAO_WEAK_RISK_DELAY_PERCENT", 150, minimum=100) / 100
        minimum = int(minimum * multiplier)
        maximum = int(maximum * multiplier)
    return random.uniform(minimum, maximum) / 1000


def _taobao_page_offset_size() -> int:
    """返回经人工验证后的分页偏移；零表示禁用第二页及更深页面。"""

    return _env_int("TAOBAO_PAGE_OFFSET_SIZE", 0, minimum=0)


def _effective_pages_per_query(requested_pages: int) -> int:
    """默认只访问首屏；只有显式配置偏移后才允许继续翻页。"""

    configured = _env_int("TAOBAO_MAX_PAGES_PER_QUERY", 1, minimum=1)
    effective = min(requested_pages, configured)
    if effective > 1 and _taobao_page_offset_size() <= 0:
        return 1
    return effective


def _search_page_url(base_url: str, query: str, page_number: int) -> str:
    """构造淘宝搜索地址；深页必须同时带经验证的 offset，避免 page 参数失效。"""

    params: dict[str, Any] = {
        "page": page_number,
        "q": query,
        "search_type": "item",
        "tab": "all",
    }
    if page_number > 1:
        offset_size = _taobao_page_offset_size()
        if offset_size <= 0:
            raise ValueError("淘宝深页访问未配置 TAOBAO_PAGE_OFFSET_SIZE")
        params["s"] = (page_number - 1) * offset_size
    return f"{base_url}?{urlencode(params)}"


def _stable_search_url(url: str) -> str:
    """移除动态参数，仅保留可判断分页是否真正变化的稳定查询字段。"""

    parsed = urlsplit(str(url or ""))
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key in {"page", "q", "s", "search_type", "tab"}
    ]
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{urlencode(sorted(kept))}"


def _duplicate_page_reason(
    previous_url: str, previous_ids: set[str], current_url: str, current_ids: set[str],
) -> str:
    """识别最终 URL 未翻页或商品 ID 高度重复，避免继续累积风控请求。"""

    if previous_url and _stable_search_url(previous_url) == _stable_search_url(current_url):
        return "same_final_url"
    if not previous_ids or not current_ids:
        return ""
    overlap = len(previous_ids & current_ids) / min(len(previous_ids), len(current_ids))
    threshold = _env_int("TAOBAO_DUPLICATE_PAGE_THRESHOLD_PERCENT", 80, minimum=1) / 100
    return "high_item_overlap" if overlap >= min(threshold, 1.0) else ""


def _search_audit_status(
    page_audits: list[dict[str, Any]], planned_pages: int, stop_reason: str,
) -> TaobaoCollectionStatus:
    """根据每页审计聚合搜索状态，门禁优先于普通网络异常。"""

    statuses = {str(item.get("status") or "") for item in page_audits}
    if "access_gate" in statuses or stop_reason in {
        "risk_cooldown_active", "request_budget_exhausted",
    }:
        return TaobaoCollectionStatus.BLOCKED
    if stop_reason == "risk_state_error":
        return TaobaoCollectionStatus.ERROR
    if "error" in statuses or "timeout" in statuses or len(page_audits) != planned_pages:
        if stop_reason in {
            "candidate_limit_reached", "pagination_duplicate_detected",
        } and not ({"error", "timeout"} & statuses):
            return TaobaoCollectionStatus.SUCCESS
        return TaobaoCollectionStatus.ERROR
    return TaobaoCollectionStatus.SUCCESS


class TaobaoPlaywrightAdapter:
    """淘宝搜索与商详页适配器，输出与 Amazon 采集器兼容的原始记录。"""

    kind = ProductSourceKind.TAOBAO
    search_url = "https://s.taobao.com/search"

    def normalize_image_url(self, url: str) -> str:
        """移除淘宝 CDN 尺寸后缀，优先下载原始详情图。"""

        value = _normalize_url(url)
        # 淘宝/天猫常见 ``.jpg_80x80.jpg``、``_430x430q90.jpg`` 和
        # ``.jpg_.webp`` 都是派生缩略图；仅移除末尾派生段，不改动商品图片主键。
        derived_suffix = (
            r"(\.(?:jpe?g|png|webp))_(?:\d+x\d+(?:q\d+)?|q\d+|\.webp)"
            r"(?:\.(?:jpe?g|png|webp))?(?=\?|#|$)"
        )
        # 搜索卡片 URL 可能叠加尺寸和 WebP 两层派生后缀，例如
        # ``.jpg_580x580q90.jpg_.webp``；逐层剥离后才能得到原图 URL。
        while True:
            normalized = re.sub(derived_suffix, r"\1", value, flags=re.I)
            if normalized == value:
                break
            value = normalized
        value = re.sub(
            r"_\d+x\d+(?:q\d+)?(?=\.(?:jpe?g|png|webp)(?:\?|#|$))",
            "",
            value,
            flags=re.I,
        )
        return value

    def collect_candidates(self, request: ProductSearchRequest) -> ProductCollectionResult:
        """用 Playwright 采集淘宝搜索页，并记录 CAPTCHA/登录页而不绕过。"""

        started = datetime.now().astimezone()
        records: dict[str, dict[str, Any]] = {}
        issues: list[dict[str, Any]] = []
        page_audits: list[dict[str, Any]] = []
        requested_pages = len(request.queries) * request.pages
        effective_pages = _effective_pages_per_query(request.pages)
        planned_pages = len(request.queries) * effective_pages
        render_wait_ms = _taobao_render_wait_ms()
        stop_reason = ""
        risk_guard: dict[str, Any] = {}
        active_profile_dir: Path | None = None
        previous_urls: dict[str, str] = {}
        previous_ids: dict[str, set[str]] = {}
        request.output_dir.mkdir(parents=True, exist_ok=True)

        def prelaunch_check(profile_dir: Path | None) -> None:
            """在 Profile 锁内记住路径并执行跨任务保护检查。"""

            nonlocal active_profile_dir
            active_profile_dir = profile_dir
            _check_risk_before_launch(profile_dir)

        try:
            with sync_playwright() as playwright:
                with taobao_browser_context(
                    playwright, headed=request.headed, prelaunch_check=prelaunch_check,
                ) as context:
                    page = context.new_page()
                    # 先覆盖每个关键词的浅页，再进入第二页，降低单关键词连续深翻风险。
                    for page_number in range(1, effective_pages + 1):
                        for query_index, query in enumerate(request.queries):
                            url = _search_page_url(self.search_url, query, page_number)
                            delay_markers: list[str] = []
                            try:
                                budget = _reserve_navigation(active_profile_dir, "search")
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
                                delay_markers = gate_markers
                                http_status = int(response.status) if response else None
                                strong_gate = http_status in {403, 429} or _has_strong_gate_marker(gate_markers)
                                found = [] if strong_gate else _parse_search_page(page, query, page_number)
                                considered = found[:request.per_page_limit]
                                # x5sec/secdev 只是常见安全脚本，不足以单独把正常零结果升级为门禁。
                                combined_gate = bool(_has_strong_gate_marker(gate_markers) and not found)
                                if strong_gate or combined_gate:
                                    # 先在内存中确定停止，状态文件写失败也不得继续下一个请求。
                                    stop_reason = "access_gate"
                                    issues.append({
                                        "stage": "search", "query": query, "page": page_number,
                                        "issue": "captcha_or_login_page", "markers": gate_markers,
                                        "http_status": http_status,
                                    })
                                    page_audits.append({
                                        "query": query, "page": page_number,
                                        "requested_url": url, "url": page.url,
                                        "title": title, "body_excerpt": body_text[:240],
                                        "http_status": http_status, "frame_urls": frame_urls[:10],
                                        "parsed_count": 0, "status": "access_gate",
                                        "gate_markers": gate_markers, "budget": budget,
                                    })
                                    try:
                                        gate_state = _record_access_gate(
                                            active_profile_dir, stage="search", markers=gate_markers,
                                        )
                                        risk_guard.update(gate_state)
                                    except Exception as error:
                                        risk_guard["state_write_error"] = type(error).__name__
                                        issues.append({
                                            "stage": "risk_guard",
                                            "issue": "risk_state_write_failed",
                                            "error": str(error)[:500],
                                        })
                                    break
                                _record_navigation_markers(active_profile_dir, gate_markers)
                                current_ids = {str(item.get("id") or "") for item in found if item.get("id")}
                                duplicate_reason = ""
                                if page_number > 1:
                                    duplicate_reason = _duplicate_page_reason(
                                        previous_urls.get(query, ""), previous_ids.get(query, set()),
                                        page.url, current_ids,
                                    )
                                if duplicate_reason:
                                    issues.append({
                                        "stage": "search", "query": query, "page": page_number,
                                        "issue": "pagination_duplicate", "reason": duplicate_reason,
                                    })
                                    page_audits.append({
                                        "query": query, "page": page_number, "requested_url": url,
                                        "url": page.url, "title": title,
                                        "http_status": http_status, "frame_urls": frame_urls[:10],
                                        "parsed_count": len(found), "considered_count": 0,
                                        "accepted_count": 0, "status": "pagination_duplicate",
                                        "duplicate_reason": duplicate_reason,
                                        "risk_markers": gate_markers, "budget": budget,
                                    })
                                    stop_reason = "pagination_duplicate_detected"
                                    break
                                previous_urls[query] = page.url
                                previous_ids[query] = current_ids
                                accepted_count = 0
                                for item in considered:
                                    existing = records.get(str(item["id"]))
                                    if existing:
                                        existing["discoveries"].extend(item["discoveries"])
                                        existing["designExtension"]["design_pictures"] = list(dict.fromkeys(
                                            existing["designExtension"].get("design_pictures", [])
                                            + item["designExtension"].get("design_pictures", [])
                                        ))
                                    else:
                                        records[str(item["id"])] = item
                                        accepted_count += 1
                                    if len(records) >= request.limit:
                                        stop_reason = "candidate_limit_reached"
                                        break
                                page_audits.append({
                                    "query": query, "page": page_number,
                                    "requested_url": url, "url": page.url,
                                    "title": title, "body_excerpt": body_text[:240],
                                    "http_status": http_status, "frame_urls": frame_urls[:10],
                                    "parsed_count": len(found),
                                    "considered_count": len(considered),
                                    "accepted_count": accepted_count,
                                    "status": "ok" if found else "no_products",
                                    "risk_markers": gate_markers,
                                    "budget": budget,
                                })
                                if not found:
                                    # 只有已通过门禁探针的页面才能记录为正常零结果。
                                    issues.append({
                                        "stage": "search", "query": query,
                                        "page": page_number, "issue": "no_products",
                                    })
                            except _TaobaoRiskPause as pause:
                                risk_guard.update(pause.audit_fields())
                                issues.append({
                                    "stage": "risk_guard", "query": query,
                                    "page": page_number, "issue": pause.reason,
                                    "remaining_seconds": pause.remaining_seconds,
                                })
                                stop_reason = pause.reason
                            except _TaobaoRiskStateError as error:
                                # 风控状态失效时立即失败关闭，不能换下一个关键词重试。
                                issues.append({
                                    "stage": "risk_guard", "query": query,
                                    "page": page_number, "issue": "risk_state_error",
                                    "error": str(error)[:500],
                                })
                                page_audits.append({
                                    "query": query, "page": page_number,
                                    "url": getattr(page, "url", url),
                                    "parsed_count": 0, "status": "error",
                                    "error": type(error).__name__,
                                })
                                stop_reason = "risk_state_error"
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
                            is_last_request = (
                                page_number == effective_pages
                                and query_index == len(request.queries) - 1
                            )
                            if (
                                not stop_reason
                                and not is_last_request
                                and _risk_state_path(active_profile_dir) is None
                            ):
                                time.sleep(_request_delay_seconds(risk_markers=delay_markers))
                            if stop_reason:
                                break
                        if stop_reason:
                            break
                    stop_reason = stop_reason or "page_budget_exhausted"
                    healthy_statuses = {"ok", "no_products", "pagination_duplicate"}
                    if stop_reason not in {
                        "access_gate", "risk_cooldown_active", "request_budget_exhausted",
                    } and page_audits and all(
                        item.get("status") in healthy_statuses for item in page_audits
                    ):
                        _record_healthy_completion(active_profile_dir, "search")
        except _TaobaoRiskPause as pause:
            risk_guard.update(pause.audit_fields())
            issues.append({
                "stage": "risk_guard", "issue": pause.reason,
                "remaining_seconds": pause.remaining_seconds,
            })
            stop_reason = pause.reason
        except _TaobaoRiskStateError as error:
            issues.append({
                "stage": "risk_guard", "issue": "risk_state_error",
                "error": str(error)[:500],
            })
            stop_reason = "risk_state_error"
        except Exception as error:
            issues.append({"stage": "browser", "issue": str(error)[:500]})
            stop_reason = stop_reason or "browser_error"
        stop_reason = stop_reason or "page_budget_exhausted"
        status = _search_audit_status(page_audits, planned_pages, stop_reason)
        audit = {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().astimezone().isoformat(),
            "queries": list(request.queries),
            "pages": request.pages,
            "configured_pages_per_query": request.pages,
            "effective_pages_per_query": effective_pages,
            "status": status.value,
            "authentication": taobao_authentication_mode(),
            "render_wait_ms": render_wait_ms,
            "requested_page_count": requested_pages,
            "planned_page_count": planned_pages,
            "expected_page_count": planned_pages,
            "attempted_page_count": len(page_audits),
            "successful_page_count": sum(
                item.get("status") in {"ok", "no_products"} for item in page_audits
            ),
            "blocked_page_count": sum(item.get("status") == "access_gate" for item in page_audits),
            "error_page_count": sum(item.get("status") in {"timeout", "error"} for item in page_audits),
            "parsed_count": sum(int(item.get("parsed_count") or 0) for item in page_audits),
            "considered_count": sum(int(item.get("considered_count") or 0) for item in page_audits),
            "candidate_limit": request.limit,
            "per_page_candidate_limit": request.per_page_limit,
            "stop_reason": stop_reason,
            "risk_guard": risk_guard,
            "page_audits": page_audits,
            "issue_count": len(issues),
            "issues": issues,
        }
        return ProductCollectionResult(self.kind, CollectionOperation.SEARCH, list(records.values()), audit)

    def enrich_details(self, request: ProductDetailRequest) -> ProductCollectionResult:
        """用同一浏览器会话补全候选商品详情和图片，数量受 limit 约束。"""

        started = datetime.now().astimezone()
        records = [dict(item) for item in request.records[:request.limit]]
        # 上游记录可能没有显式状态；未进入导航的计划项统一保留为未尝试。
        for record in records:
            record.setdefault("detail_status", "not_attempted")
        issues: list[dict[str, Any]] = []
        detail_audits: list[dict[str, Any]] = []
        detail_attempted_count = 0
        detail_succeeded_count = 0
        render_wait_ms = _taobao_render_wait_ms()
        detail_stop_reason = ""
        risk_guard: dict[str, Any] = {}
        active_profile_dir: Path | None = None
        previous_detail_markers: list[str] = []

        def prelaunch_check(profile_dir: Path | None) -> None:
            """在 Profile 锁内执行详情任务的跨任务保护检查。"""

            nonlocal active_profile_dir
            active_profile_dir = profile_dir
            _check_risk_before_launch(profile_dir)

        try:
            with sync_playwright() as playwright:
                with taobao_browser_context(
                    playwright, headed=request.headed, prelaunch_check=prelaunch_check,
                ) as context:
                    page = context.new_page()
                    for record_index, record in enumerate(records):
                        # 无持久风控状态时保留进程内节奏；持久模式由导航预约统一限速。
                        if record_index and _risk_state_path(active_profile_dir) is None:
                            time.sleep(_request_delay_seconds(risk_markers=previous_detail_markers))
                        identifier = str(record.get("id") or record.get("asin") or "")
                        try:
                            budget = _reserve_navigation(active_profile_dir, "detail")
                            detail_attempted_count += 1
                            detail_url = _canonical_detail_url(record)
                            response = page.goto(
                                detail_url,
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
                            previous_detail_markers = gate_markers
                            http_status = int(response.status) if response else None
                            if http_status in {403, 429} or _has_strong_gate_marker(gate_markers):
                                # 先终止详情循环，持久化异常不能退化为继续访问。
                                detail_stop_reason = "access_gate"
                                record["detail_status"] = "captcha_or_login_page"
                                issues.append({
                                    "stage": "detail", "id": identifier,
                                    "issue": "captcha_or_login_page", "markers": gate_markers,
                                })
                                detail_audits.append({
                                    "id": identifier, "status": "access_gate",
                                    "detail_url": detail_url,
                                    "http_status": http_status, "gate_markers": gate_markers,
                                    "budget": budget,
                                })
                                try:
                                    gate_state = _record_access_gate(
                                        active_profile_dir, stage="detail", markers=gate_markers,
                                    )
                                    risk_guard.update(gate_state)
                                except Exception as error:
                                    risk_guard["state_write_error"] = type(error).__name__
                                    issues.append({
                                        "stage": "risk_guard",
                                        "id": identifier,
                                        "issue": "risk_state_write_failed",
                                        "error": str(error)[:500],
                                    })
                                # 门禁代表当前 Profile 已进入风控，继续访问只会累积风险。
                                break
                            _record_navigation_markers(active_profile_dir, gate_markers)
                            _load_lazy_detail_content(page)
                            data = _parse_detail_page(page)
                            record["title"] = _clean_text(data.get("title")) or record.get("title", "")
                            record["description"] = _clean_text(data.get("description"))
                            record["summary"] = record["description"] or record.get("summary", "")
                            record["pricing"] = _clean_text(data.get("price")) or record.get("pricing", "")
                            existing_pictures = [
                                self.normalize_image_url(item)
                                for item in record.get("designExtension", {}).get("design_pictures", [])
                                if item
                            ]
                            detail_pictures = [
                                self.normalize_image_url(item) for item in data.get("images", []) if item
                            ]
                            pictures = list(dict.fromkeys([*existing_pictures, *detail_pictures]))
                            if pictures:
                                record["designExtension"] = {
                                    "design_pictures": list(dict.fromkeys(pictures))[:20]
                                }
                            record["detail_status"] = "success"
                            detail_succeeded_count += 1
                            detail_audits.append({
                                "id": identifier, "status": "success",
                                "detail_url": detail_url, "budget": budget,
                                "search_card_image_count": len(existing_pictures),
                                "detail_image_count": len(detail_pictures),
                                "merged_image_count": len(pictures),
                            })
                        except _TaobaoRiskPause as pause:
                            risk_guard.update(pause.audit_fields())
                            issues.append({
                                "stage": "risk_guard", "id": identifier,
                                "issue": pause.reason,
                                "remaining_seconds": pause.remaining_seconds,
                            })
                            detail_stop_reason = pause.reason
                            break
                        except _TaobaoRiskStateError as error:
                            # 风控状态不可用时停止剩余详情，避免保护失效后继续访问。
                            record["detail_status"] = "error"
                            issues.append({
                                "stage": "risk_guard", "id": identifier,
                                "issue": "risk_state_error", "error": str(error)[:500],
                            })
                            detail_audits.append({
                                "id": identifier, "status": "error",
                                "error": type(error).__name__,
                            })
                            detail_stop_reason = "risk_state_error"
                            break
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
                    if detail_audits and all(
                        item.get("status") == "success" for item in detail_audits
                    ) and len(detail_audits) == len(records):
                        _record_healthy_completion(active_profile_dir, "detail")
        except _TaobaoRiskPause as pause:
            risk_guard.update(pause.audit_fields())
            issues.append({
                "stage": "risk_guard", "issue": pause.reason,
                "remaining_seconds": pause.remaining_seconds,
            })
            detail_stop_reason = pause.reason
        except _TaobaoRiskStateError as error:
            issues.append({
                "stage": "risk_guard", "issue": "risk_state_error",
                "error": str(error)[:500],
            })
            detail_stop_reason = "risk_state_error"
        except Exception as error:
            issues.append({"stage": "browser", "issue": str(error)[:500]})
            detail_stop_reason = detail_stop_reason or "browser_error"
        if detail_stop_reason in {
            "access_gate", "risk_cooldown_active", "request_budget_exhausted",
        } or any(item.get("status") == "access_gate" for item in detail_audits):
            status = TaobaoCollectionStatus.BLOCKED
        elif (
            detail_stop_reason == "risk_state_error"
            or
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
            "detail_requested_count": request.limit,
            "detail_planned_count": len(records),
            "detail_attempted": detail_attempted_count,
            "detail_attempted_count": detail_attempted_count,
            "detail_succeeded": detail_succeeded_count,
            "detail_succeeded_count": detail_succeeded_count,
            "detail_skipped_count": len(records) - detail_attempted_count,
            "stop_reason": detail_stop_reason or "detail_completed",
            "risk_guard": risk_guard,
            "detail_audits": detail_audits,
            "render_wait_ms": render_wait_ms,
            "authentication": taobao_authentication_mode(),
            "issue_count": len(issues),
            "issues": issues,
        }
        return ProductCollectionResult(self.kind, CollectionOperation.DETAIL, records, audit)
