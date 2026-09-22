"""可复用的规则中心 Playwright 抓取器。

本模块只负责浏览器交互和页面解析，不直接写数据库。平台名称、起始链接、
规则 URL 识别表达式以及选择器均通过 ``PlatformConfig`` 注入，便于后续接入
其他电商平台；默认配置仅用于当前 Voghion 示例。
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import Page, sync_playwright
except ImportError:  # 允许在只运行数据库单测时不安装浏览器依赖
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment,misc]
    Page = Any  # type: ignore[misc,assignment]
    sync_playwright = None  # type: ignore[assignment]


LOGGER = logging.getLogger(__name__)


class PageBlockedError(RuntimeError):
    """目标站点返回验证码、登录或机器人拦截页面时抛出的异常。"""


DEFAULT_PLATFORM = "voghion"
# Voghion 规则首页包含分类入口；详情页只适合通过 --only-url 抓单条规则。
DEFAULT_START_URL = "https://merchant.voghion.com/zh/rules"
DEFAULT_RULE_PATTERN = r"(?:^|/)(?P<slug>[^/?#]*r-[A-Za-z0-9_-]+)$"
DEFAULT_CATALOG_API_BASE_URL = "https://pre-tools.voghion.com/voghion-merchant"
DEFAULT_CATALOG_API_CATEGORY_PATH = "/docCategory/merchant/querySimpleList"
DEFAULT_CATALOG_API_PAGE_PATH = "/document/merchant/translate/queryPage"
DEFAULT_CATALOG_API_DETAIL_PATH = "/document/merchant/translate/queryDetail"


def _clean_text(value: Any) -> str:
    """压缩网页空白并移除首尾空格。"""

    return re.sub(r"\s+", " ", str(value or "")).strip()


def _now_iso() -> str:
    """生成带 UTC 时区的抓取时间。"""

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha256(value: str) -> str:
    """计算正文 UTF-8 SHA-256 指纹。"""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PlatformConfig:
    """单个平台的可替换抓取配置。

    新平台通常只需要更换 ``platform``、``start_url`` 和
    ``rule_url_pattern``；若 DOM 结构差异较大，再覆盖选择器集合即可。
    """

    platform: str = DEFAULT_PLATFORM
    start_url: str = DEFAULT_START_URL
    rule_url_pattern: str = DEFAULT_RULE_PATTERN
    same_origin_only: bool = True
    locale: str = "zh-CN"
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
    sidebar_selectors: tuple[str, ...] = (
        "aside",
        "nav",
        "[role='navigation']",
        "[class*='sidebar' i]",
        "[class*='side-bar' i]",
        "[class*='menu' i]",
        "[class*='catalog' i]",
        "[class*='drawer' i]",
    )
    content_selectors: tuple[str, ...] = (
        "main",
        "[role='main']",
        "article",
        "[class*='markdown' i]",
        "[class*='rich-text' i]",
        "[class*='article' i]",
        "[class*='detail' i]",
        "[class*='content' i]",
    )
    # 接口字段可由其他平台配置覆盖；Voghion 默认启用其公开目录/详情接口。
    catalog_api_base_url: str = ""
    catalog_api_category_path: str = ""
    catalog_api_page_path: str = ""
    catalog_api_detail_path: str = ""
    catalog_api_page_size: int = 100
    catalog_api_type: int = 0
    catalog_api_language_code: str = "zh"

    def __post_init__(self) -> None:
        """为默认 Voghion 配置补齐接口地址，其他平台保持接口关闭。"""

        if self.platform.strip().lower() != DEFAULT_PLATFORM:
            return
        defaults = {
            "catalog_api_base_url": DEFAULT_CATALOG_API_BASE_URL,
            "catalog_api_category_path": DEFAULT_CATALOG_API_CATEGORY_PATH,
            "catalog_api_page_path": DEFAULT_CATALOG_API_PAGE_PATH,
            "catalog_api_detail_path": DEFAULT_CATALOG_API_DETAIL_PATH,
        }
        for field_name, default_value in defaults.items():
            if not getattr(self, field_name):
                object.__setattr__(self, field_name, default_value)

    def catalog_api_enabled(self) -> bool:
        """判断是否已配置完整的分类、分页和详情接口。"""

        return all(
            (
                self.catalog_api_base_url.strip(),
                self.catalog_api_category_path.strip(),
                self.catalog_api_page_path.strip(),
                self.catalog_api_detail_path.strip(),
            )
        )

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> "PlatformConfig":
        """从 JSON 配置映射构造配置，并过滤未知字段。"""

        fields = set(cls.__dataclass_fields__)
        data = {key: value for key, value in values.items() if key in fields}
        for key in ("sidebar_selectors", "content_selectors"):
            if key in data and isinstance(data[key], list):
                data[key] = tuple(str(item) for item in data[key])
        return cls(**data)

    def normalized_platform(self) -> str:
        """返回安全的平台标识，避免平台名进入路径时产生分隔符。"""

        value = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.platform.strip())
        return value.strip("._") or "platform"


@dataclass(frozen=True)
class RuleIndexItem:
    """目录页中可用于轻量比对的规则条目。"""

    platform: str
    rule_slug: str
    title: str
    category_path: tuple[str, ...]
    url: str
    updated_at: str = ""
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转换为 JSON/日志友好的字典。"""

        data = asdict(self)
        data["category_path"] = list(self.category_path)
        return data


@dataclass(frozen=True)
class RuleSnapshot:
    """单篇规则正文及其元数据快照。"""

    platform: str
    rule_slug: str
    title: str
    category_path: tuple[str, ...]
    url: str
    version_date: str
    content_text: str
    content_html: str
    content_hash: str
    scraped_at: str
    source_updated_at: str = ""
    effective_date: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转换为普通字典。"""

        data = asdict(self)
        data["category_path"] = list(self.category_path)
        return data


@dataclass(frozen=True)
class RuleProbe:
    """增量巡检使用的轻量页面探针结果。"""

    updated_at: str = ""
    content_hash: str = ""
    snapshot: RuleSnapshot | None = None


def _extract_slug(url: str, pattern: str) -> str:
    """按平台表达式从 URL 路径提取规则唯一标识。"""

    path = unquote(urlparse(url).path).rstrip("/")
    last_segment = path.rsplit("/", 1)[-1]
    try:
        match = re.search(pattern, path)
    except re.error as exc:
        raise ValueError(f"规则 URL 正则无效: {pattern}") from exc
    if not match:
        return ""
    return _clean_text(match.groupdict().get("slug") or match.group(0) or last_segment)


def _extract_rule_id(url: str) -> int | None:
    """从规则 URL 的 ``-r-数字`` 或查询参数中提取平台规则 ID。"""

    parsed = urlparse(url)
    query_id = parse_qs(parsed.query).get("id")
    if query_id and str(query_id[0]).isdigit():
        return int(query_id[0])
    match = re.search(r"-r-(\d+)(?:$|[?#])", unquote(parsed.path))
    return int(match.group(1)) if match else None


def _date_like(value: str) -> str:
    """从混合文本中提取可比较的日期/更新时间片段。"""

    text = _clean_text(value)
    patterns = (
        r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?",
        r"\d{4}年\d{1,2}月\d{1,2}日?(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?)?",
        r"\d{1,2}月\d{1,2}日(?:\s+\d{1,2}:\d{2})?",
        r"(?:今天|昨日|昨天|前天|今日|刚刚|小时前|分钟前)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return match.group(0)
    return ""


def _is_catalog_url(url: str) -> bool:
    """识别 Voghion 分类详情页 URL，而不是具体规则正文 URL。"""

    parsed = urlparse(url)
    return (
        parsed.path.rstrip("/").endswith("/rule-details")
        and bool(parse_qs(parsed.query).get("id"))
    )


class RuleScraper(AbstractContextManager["RuleScraper"]):
    """基于 Playwright 的通用规则目录/正文抓取器。"""

    def __init__(
        self,
        config: PlatformConfig | None = None,
        *,
        headless: bool = True,
        timeout_ms: int = 45_000,
        retries: int = 3,
        delay_seconds: float = 0.8,
        browser_args: Sequence[str] = (),
        playwright_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config or PlatformConfig()
        self.headless = bool(headless)
        self.timeout_ms = max(1_000, int(timeout_ms))
        self.retries = max(1, int(retries))
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.browser_args = tuple(browser_args)
        self._playwright_factory = playwright_factory or sync_playwright
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._last_request_at = 0.0

    def __enter__(self) -> "RuleScraper":
        """启动 Playwright 浏览器上下文。"""

        if self._playwright_factory is None:
            raise RuntimeError(
                "未安装 Playwright，请先执行 pip install playwright 并安装浏览器"
            )
        self._playwright = self._playwright_factory().start()
        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            args=list(self.browser_args),
        )
        self._context = self._browser.new_context(
            locale=self.config.locale,
            user_agent=self.config.user_agent,
            extra_http_headers={"Accept-Language": self.config.locale},
        )
        self._page = self._context.new_page()
        self._page.set_default_timeout(self.timeout_ms)
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        """按创建逆序释放浏览器资源。"""

        self.close()

    def close(self) -> None:
        """安全关闭页面、上下文、浏览器和 Playwright。"""

        for resource in (self._page, self._context, self._browser, self._playwright):
            if resource is None:
                continue
            try:
                if resource is self._playwright:
                    resource.stop()
                else:
                    resource.close()
            except Exception:  # 清理阶段不遮蔽原始异常
                LOGGER.debug("关闭 Playwright 资源失败", exc_info=True)
        self._page = self._context = self._browser = self._playwright = None

    @property
    def page(self) -> Page:
        """获取已启动的 Playwright 页面。"""

        if self._page is None:
            raise RuntimeError("请在 RuleScraper 上下文中使用页面操作")
        return self._page

    def _throttle(self) -> None:
        """控制请求间隔，降低对目标站点的瞬时压力。"""

        elapsed = time.monotonic() - self._last_request_at
        wait = self.delay_seconds - elapsed
        if wait > 0:
            time.sleep(wait)

    def _goto(self, url: str) -> Page:
        """带有限重试的页面访问。"""

        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                LOGGER.debug("访问页面 attempt=%s url=%s", attempt, url)
                response = self.page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                self._last_request_at = time.monotonic()
                # 动态菜单和异步正文给出短暂渲染窗口，具体等待不依赖网络空闲。
                self.page.wait_for_timeout(min(1_000, max(100, int(self.delay_seconds * 1000))))
                try:
                    # Voghion 的 500 响应先返回公共壳层，正文约数秒后由前端补齐。
                    # 分类页正文可能很短，因此同时等待规则/分类链接出现。
                    self.page.wait_for_function(
                        r"""() => {
                          const text = (document.body?.innerText || '').trim();
                          const hasContentRoot = !!document.querySelector(
                            'article, main, [role="main"], [class*="markdown" i], [class*="rich-text" i]'
                          );
                          const candidateLinks = [...document.querySelectorAll('a[href]')].filter(anchor => {
                            const href = anchor.href || '';
                            return /\/rule-details(?:\?|\/)/.test(href)
                              || /-r-[A-Za-z0-9_-]+(?:$|[?#])/.test(href);
                          }).length;
                          return text.length > 500 || hasContentRoot || candidateLinks >= 2;
                        }""",
                        timeout=min(6_000, max(2_000, self.timeout_ms // 6)),
                    )
                except Exception:
                    # 让后续状态判断决定是否重试；这里不吞掉真正的 HTTP/空页面错误。
                    LOGGER.debug("等待动态正文超时: %s", url, exc_info=True)
                self._check_blocked_page()
                # Voghion 当前入口偶尔返回 HTTP 500，但前端仍会渲染完整规则正文。
                # 只有响应错误且页面没有任何可解析内容时才重试，避免把有效页面误判为失败。
                status = int(getattr(response, "status", 200)) if response is not None else 200
                if status >= 400:
                    # 配置了目录 API 时，页面仅用于承载同源/跨域 fetch；SSR 500 不应阻断接口调用。
                    if self.config.catalog_api_enabled():
                        LOGGER.warning(
                            "[HTTP STATUS] 页面响应为 HTTP %s，继续使用已配置规则接口: %s",
                            status,
                            url,
                        )
                        return self.page
                    rendered = self.page.evaluate(
                        r"""() => ({
                          textLength: (document.body?.innerText || '').trim().length,
                          hasContentRoot: !!document.querySelector(
                            'article, main, [role="main"], [class*="markdown" i], [class*="rich-text" i]'
                          ),
                          candidateLinks: [...document.querySelectorAll('a[href]')].filter(anchor => {
                            const href = anchor.href || '';
                            return /\/rule-details(?:\?|\/)/.test(href)
                              || /-r-[A-Za-z0-9_-]+(?:$|[?#])/.test(href);
                          }).length
                        })"""
                    ) or {}
                    rendered_length = int(rendered.get("textLength") or 0)
                    if (
                        rendered_length <= 500
                        and not rendered.get("hasContentRoot")
                        and int(rendered.get("candidateLinks") or 0) < 2
                    ):
                        raise RuntimeError(f"HTTP {status}")
                    LOGGER.warning(
                        "[HTTP STATUS] 页面响应为 HTTP %s，但已渲染正文 (%s 字符)，继续解析: %s",
                        status,
                        rendered_length,
                        url,
                    )
                return self.page
            except (PlaywrightTimeoutError, TimeoutError) as exc:
                last_error = exc
                LOGGER.warning("[RETRY] 页面加载超时 (%s/%s): %s", attempt, self.retries, url)
            except Exception as exc:
                last_error = exc
                LOGGER.warning("[RETRY] 页面加载失败 (%s/%s): %s", attempt, self.retries, exc)
            if attempt < self.retries:
                time.sleep(min(5.0, self.delay_seconds * (attempt + 1)))
        raise RuntimeError(f"页面加载失败: {url}") from last_error

    def _check_blocked_page(self) -> None:
        """识别常见拦截页并停止解析，避免污染版本库。"""

        try:
            title = _clean_text(self.page.title()).lower()
        except Exception:
            title = ""
        current_url = str(getattr(self.page, "url", "") or "").lower()
        try:
            marker_text = _clean_text(
                self.page.evaluate("() => (document.body?.innerText || '').slice(0, 1200)")
            ).lower()
        except Exception:
            marker_text = ""
        blocked_tokens = (
            "captcha",
            "robot check",
            "access denied",
            "安全验证",
            "人机验证",
            "验证码",
        )
        login_tokens = ("/login", "登录", "sign in", "signin")
        if any(token in f"{current_url} {title} {marker_text}" for token in blocked_tokens):
            raise PageBlockedError("页面触发验证码或机器人拦截")
        if any(token in current_url for token in login_tokens):
            raise PageBlockedError("页面要求登录，未尝试绕过认证")

    def _expand_sidebar(self) -> None:
        """反复展开侧栏中的折叠节点并滚动可滚动容器触发懒加载。"""

        selectors = ", ".join(self.config.sidebar_selectors)
        for _ in range(6):
            clicked = self.page.evaluate(
                """selectors => {
                  const roots = [...document.querySelectorAll(selectors)];
                  const scope = roots.length ? roots : [document];
                  let count = 0;
                  for (const root of scope) {
                    for (const node of root.querySelectorAll('[aria-expanded="false"], [data-state="closed"], .collapsed, .is-collapsed')) {
                      const rect = node.getBoundingClientRect();
                      if (rect.width && rect.height) { node.click(); count += 1; }
                    }
                  }
                  return count;
                }""",
                selectors,
            )
            if clicked:
                self.page.wait_for_timeout(150)
            if not clicked:
                break
        self.page.evaluate(
            """selectors => {
              const roots = [...document.querySelectorAll(selectors)];
              for (const root of (roots.length ? roots : [document])) {
                const nodes = [root, ...root.querySelectorAll('*')];
                for (const node of nodes) {
                  if (node.scrollHeight > node.clientHeight + 20) node.scrollTop = node.scrollHeight;
                }
              }
              window.scrollTo(0, document.body.scrollHeight);
            }""",
            selectors,
        )
        self.page.wait_for_timeout(200)

    def _catalog_scope_selector(self) -> str:
        """返回侧栏选择器组合。"""

        return ", ".join(self.config.sidebar_selectors)

    def build_rule_item(self, url: str) -> RuleIndexItem:
        """根据明确的规则 URL 构造单条目录项，不访问目录页。"""

        target_url = urljoin(self.config.start_url, str(url or "").strip())
        if not target_url:
            raise ValueError("规则 URL 不能为空")
        slug = _extract_slug(target_url, self.config.rule_url_pattern)
        if not slug:
            raise ValueError(
                f"无法从规则 URL 提取 slug，请检查 --rule-pattern: {target_url}"
            )
        # 单规则模式的标题和分类在正文页再补齐，避免为读取元数据额外请求一次。
        return RuleIndexItem(
            platform=self.config.platform,
            rule_slug=slug,
            title=slug,
            category_path=(),
            url=target_url,
        )

    def _crawl_catalog_dom(self, start_url: str | None = None) -> list[RuleIndexItem]:
        """递归访问目录入口和分类页，提取去重后的完整规则目录。"""

        first_url = start_url or self.config.start_url
        pending: deque[tuple[str, tuple[str, ...]]] = deque([(first_url, ())])
        scheduled = {first_url.split("#", 1)[0]}
        visited: set[str] = set()
        results: dict[str, RuleIndexItem] = {}

        while pending:
            page_url, inherited_path = pending.popleft()
            normalized_page_url = page_url.split("#", 1)[0]
            if normalized_page_url in visited:
                continue
            visited.add(normalized_page_url)

            self._goto(normalized_page_url)
            self._expand_sidebar()
            raw_items = self.page.evaluate(
                """({scopeSelector, baseUrl}) => {
                  const roots = [...document.querySelectorAll(scopeSelector)];
                  // 侧栏选择器不一定覆盖实际目录，加入 document 作为兜底避免漏规则。
                  const scopes = roots.length ? [...roots, document] : [document];
                  const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                  const anchors = scopes.flatMap(scope => [...scope.querySelectorAll('a[href]')]);
                  return anchors.map(anchor => {
                    const href = new URL(anchor.getAttribute('href'), baseUrl).href;
                    const title = clean(anchor.innerText || anchor.textContent);
                    const holder = anchor.closest('li, [role="treeitem"], [class*="menu-item" i], [class*="catalog-item" i], [class*="item" i]') || anchor.parentElement;
                    const holderText = clean(holder?.innerText || '');
                    const attrs = [anchor.getAttribute('data-updated-at'), anchor.getAttribute('data-update-time'),
                      anchor.getAttribute('datetime'), anchor.getAttribute('title'), anchor.getAttribute('aria-label')].filter(Boolean);
                    const path = [];
                    let node = anchor.closest('li, [role="treeitem"], [class*="menu-item" i], [class*="catalog-item" i]');
                    while (node) {
                      const own = clean(node.querySelector(':scope > a, :scope > span, :scope > button')?.innerText || '');
                      if (own && !path.includes(own)) path.unshift(own);
                      node = node.parentElement?.closest('li, [role="treeitem"], [class*="menu-item" i], [class*="catalog-item" i]');
                    }
                    return {href, title, holderText, attrs, path};
                  });
                }""",
                {"scopeSelector": self._catalog_scope_selector(), "baseUrl": self.page.url},
            )

            for raw_item in raw_items:
                href = urljoin(self.page.url, str(raw_item.get("href") or "")).split("#", 1)[0]
                if not href:
                    continue
                if self.config.same_origin_only and urlparse(href).netloc != urlparse(self.page.url).netloc:
                    continue

                raw_title = _clean_text(raw_item.get("title"))
                raw_path = [
                    _clean_text(value)
                    for value in raw_item.get("path", [])
                    if _clean_text(value) and _clean_text(value) != raw_title
                ]
                if _is_catalog_url(href):
                    # 分类卡片本身不是规则；继续 BFS，并把卡片标题作为下一级目录。
                    child_path = tuple(inherited_path)
                    if raw_title and raw_title not in {"更多", "更多 >", ">"}:
                        child_path = child_path + (raw_title,)
                    if href not in scheduled:
                        scheduled.add(href)
                        pending.append((href, child_path))
                    continue

                slug = _extract_slug(href, self.config.rule_url_pattern)
                if not slug:
                    continue
                title = raw_title or slug
                path_values = raw_path or list(inherited_path)
                updated = ""
                for value in raw_item.get("attrs", []):
                    updated = _date_like(str(value))
                    if updated:
                        break
                if not updated:
                    updated = _date_like(str(raw_item.get("holderText") or ""))
                summary = _clean_text(raw_item.get("holderText"))
                if summary == title:
                    summary = ""
                results[slug] = RuleIndexItem(
                    platform=self.config.platform,
                    rule_slug=slug,
                    title=title,
                    category_path=tuple(path_values),
                    url=href,
                    updated_at=updated,
                    summary=summary[:500],
                )

            # 允许直接把某个规则详情页作为目录入口时至少收录当前页本身。
            current_slug = _extract_slug(self.page.url, self.config.rule_url_pattern)
            if current_slug and current_slug not in results:
                current_title = _clean_text(self.page.title()).split("|")[0].strip() or current_slug
                results[current_slug] = RuleIndexItem(
                    platform=self.config.platform,
                    rule_slug=current_slug,
                    title=current_title,
                    category_path=inherited_path,
                    url=self.page.url,
                )

        if not results:
            raise RuntimeError(f"目录未发现任何规则链接: {first_url}")
        LOGGER.info(
            "[CATALOG] 发现 %s 个规则、访问 %s 个目录页",
            len(results),
            len(visited),
        )
        return list(results.values())

    def _api_post(self, path: str, payload: Mapping[str, Any]) -> Any:
        """通过当前 Playwright 页面调用平台配置的 JSON POST 接口。"""

        endpoint = path if path.startswith(("http://", "https://")) else (
            self.config.catalog_api_base_url.rstrip("/")
            + "/"
            + path.lstrip("/")
        )
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                result = self.page.evaluate(
                    """async ({endpoint, payload}) => {
                      const response = await fetch(endpoint, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                      });
                      const text = await response.text();
                      let body;
                      try { body = JSON.parse(text); }
                      catch (error) { throw new Error(`接口返回非 JSON (${response.status})`); }
                      return {status: response.status, body};
                    }""",
                    {"endpoint": endpoint, "payload": dict(payload)},
                )
                self._last_request_at = time.monotonic()
                status = int(result.get("status") or 0)
                body = result.get("body")
                if status >= 400 or not isinstance(body, dict):
                    raise RuntimeError(f"规则接口请求失败 HTTP {status}: {endpoint}")
                if body.get("success") is False or body.get("rtn_code") not in (None, "", "0000", 0):
                    raise RuntimeError(
                        f"规则接口返回失败 ({body.get('rtn_code')}): {body.get('rtn_msg')}"
                    )
                return body.get("data")
            except Exception as error:
                last_error = error
                LOGGER.warning(
                    "[API RETRY] 请求失败 (%s/%s): %s",
                    attempt,
                    self.retries,
                    error,
                )
                if attempt < self.retries:
                    time.sleep(min(5.0, self.delay_seconds * (attempt + 1)))
        raise RuntimeError(f"规则接口请求失败: {endpoint}") from last_error

    def _api_rule_url(self, title: str, rule_id: int | str) -> str:
        """按 Voghion 详情路由规则生成可访问的规则 URL。"""

        parsed = urlparse(self.config.start_url)
        parent_path = parsed.path.rsplit("/", 1)[0].rstrip("/") + "/"
        origin = f"{parsed.scheme}://{parsed.netloc}{parent_path}"
        safe_title = quote(_clean_text(title) or f"rule-{rule_id}", safe="")
        return urljoin(origin, f"{safe_title}-r-{int(rule_id)}")

    def _api_html_to_text(self, content_html: str) -> str:
        """在浏览器 DOM 中把详情接口 HTML 转为正文文本。"""

        raw_text = str(
            self.page.evaluate(
                """html => {
                  const root = document.createElement('div');
                  root.innerHTML = html || '';
                  root.querySelectorAll('script, style, noscript, template').forEach(node => node.remove());
                  let value = (root.innerText || root.textContent || '')
                    .replace(/\\r/g, '').replace(/[ \\t]+\\n/g, '\\n').trim();
                  // 有些规则是图片案例库，保留图片地址作为可哈希、可追踪的正文占位。
                  if (!value) {
                    value = [...root.querySelectorAll('img')]
                      .map(node => `[图片] ${node.getAttribute('alt') || node.getAttribute('src') || ''}`.trim())
                      .filter(Boolean)
                      .join('\\n');
                  }
                  return value;
                }""",
                content_html,
            )
            or ""
        )
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    def _api_detail_for_item(self, item: RuleIndexItem) -> Mapping[str, Any]:
        """读取单条规则详情接口，确保请求使用当前浏览器页面上下文。"""

        rule_id = _extract_rule_id(item.url)
        if rule_id is None:
            raise ValueError(f"无法从规则 URL 提取接口 ID: {item.url}")
        if not self.page.url or self.page.url == "about:blank":
            self._goto(self.config.start_url)
        data = self._api_post(
            self.config.catalog_api_detail_path,
            {
                "type": self.config.catalog_api_type,
                "languageCode": self.config.catalog_api_language_code
                or self.config.locale.split("-", 1)[0],
                "id": rule_id,
            },
        )
        if not isinstance(data, dict):
            raise RuntimeError(f"规则详情接口返回格式异常: {item.url}")
        return data

    def _has_rendered_rule_content(self) -> bool:
        """确认 DOM 回退页存在真实正文根节点，避免把 SSR 错误壳层入库。"""

        return bool(
            self.page.evaluate(
                """() => [...document.querySelectorAll(
                  'article, main, [role="main"], [class*="markdown" i],
                  [class*="rich-text" i], [class*="article" i], [class*="detail" i],
                  [class*="content" i]
                )].some(node => {
                  if (node.closest('nav, aside, header, footer')) return false;
                  return (node.innerText || node.textContent || '').trim().length >= 100;
                })"""
            )
        )

    def _snapshot_from_api_data(
        self,
        item: RuleIndexItem,
        data: Mapping[str, Any],
    ) -> RuleSnapshot:
        """把 Voghion 详情接口返回值转换为统一规则快照。"""

        content_html = str(data.get("text") or "").strip()
        content_text = self._api_html_to_text(content_html)
        if not content_text:
            raise ValueError(f"规则详情接口正文为空: {item.url}")
        updated = _date_like(str(data.get("updateTimeStr") or "")) or item.updated_at
        categories = tuple(
            value
            for value in (
                _clean_text(data.get("firstDocCategoryName")),
                _clean_text(data.get("secondDocCategoryName")),
            )
            if value
        )
        return RuleSnapshot(
            platform=self.config.platform,
            rule_slug=item.rule_slug,
            title=_clean_text(data.get("title")) or item.title or item.rule_slug,
            category_path=item.category_path or categories,
            url=item.url,
            version_date=updated or _now_iso(),
            content_text=content_text,
            content_html=content_html,
            content_hash=_sha256(content_text),
            scraped_at=_now_iso(),
            source_updated_at=updated,
            effective_date="",
        )

    def _crawl_catalog_api(self, start_url: str | None = None) -> list[RuleIndexItem]:
        """通过分类树和分页接口发现 Voghion 全量规则。"""

        self._goto(start_url or self.config.start_url)
        language = self.config.catalog_api_language_code or self.config.locale.split("-", 1)[0]
        category_data = self._api_post(
            self.config.catalog_api_category_path,
            {"type": self.config.catalog_api_type, "languageCode": language},
        )
        if not isinstance(category_data, list):
            raise RuntimeError("规则分类接口返回格式异常，缺少 data 列表")

        pending: deque[tuple[Mapping[str, Any], tuple[str, ...]]] = deque(
            (node, ()) for node in category_data if isinstance(node, dict)
        )
        results: dict[str, RuleIndexItem] = {}
        queried_categories = 0
        while pending:
            category, parent_path = pending.popleft()
            name = _clean_text(category.get("name"))
            category_path = parent_path + ((name,) if name else ())
            children = category.get("children")
            if isinstance(children, list) and children:
                pending.extend(
                    (child, category_path)
                    for child in children
                    if isinstance(child, dict)
                )
                continue

            category_id = category.get("id")
            if category_id in (None, ""):
                continue
            queried_categories += 1
            page_number = 1
            while True:
                page_data = self._api_post(
                    self.config.catalog_api_page_path,
                    {
                        "type": self.config.catalog_api_type,
                        "languageCode": language,
                        "docCategoryId": int(category_id),
                        "pageNum": page_number,
                        "pageSize": max(1, int(self.config.catalog_api_page_size)),
                    },
                )
                if not isinstance(page_data, dict):
                    raise RuntimeError(f"分类 {category_id} 分页接口返回格式异常")
                records = page_data.get("records") or []
                for record in records:
                    if not isinstance(record, dict) or record.get("id") in (None, ""):
                        continue
                    rule_id = int(record["id"])
                    title = _clean_text(record.get("title")) or f"rule-{rule_id}"
                    url = self._api_rule_url(title, rule_id)
                    slug = _extract_slug(url, self.config.rule_url_pattern)
                    if not slug:
                        continue
                    results[slug] = RuleIndexItem(
                        platform=self.config.platform,
                        rule_slug=slug,
                        title=title,
                        category_path=category_path,
                        url=url,
                        updated_at=_date_like(str(record.get("updateTimeStr") or "")),
                        summary="",
                    )
                page_count = max(1, int(page_data.get("pageCount") or 1))
                if page_number >= page_count or not records:
                    break
                page_number += 1

        if not results:
            raise RuntimeError("Voghion 分类接口未发现任何规则")
        LOGGER.info(
            "[CATALOG API] 发现 %s 个规则，查询 %s 个叶子分类",
            len(results),
            queried_categories,
        )
        return list(results.values())

    def crawl_catalog(self, start_url: str | None = None) -> list[RuleIndexItem]:
        """优先使用平台目录 API；未配置 API 时回退到 Playwright DOM BFS。"""

        if self.config.catalog_api_enabled():
            return self._crawl_catalog_api(start_url)
        return self._crawl_catalog_dom(start_url)

    def _extract_page_data(self, *, include_html: bool = True) -> dict[str, Any]:
        """从当前页面选择正文候选，并抽取元标签和面包屑。"""

        return self.page.evaluate(
            """({contentSelectors, includeHtml = true}) => {
              const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
              const rawTextOf = node => (node?.innerText || node?.textContent || '')
                .replace(/\\r/g, '').replace(/[ \\t]+\\n/g, '\\n').trim();
              const textOf = node => clean(rawTextOf(node));
              const firstText = selectors => {
                for (const selector of selectors) {
                  const node = document.querySelector(selector);
                  const value = node?.tagName === 'META' ? clean(node.content) : textOf(node);
                  if (value) return value;
                }
                return '';
              };
              const meta = names => {
                for (const name of names) {
                  const node = document.querySelector(`meta[name="${name}"], meta[property="${name}"]`);
                  if (node?.content) return clean(node.content);
                }
                return '';
              };
              const candidates = [];
              for (const selector of contentSelectors) {
                for (const node of document.querySelectorAll(selector)) {
                  const text = rawTextOf(node);
                  if (text.length >= 20 && !node.closest('nav, aside, header, footer')) {
                    candidates.push({node, text, score: text.length + (selector === 'main' || selector === 'article' ? 10000 : 0)});
                  }
                }
              }
              if (!candidates.length && document.body) candidates.push({node: document.body, text: rawTextOf(document.body), score: 1});
              candidates.sort((a, b) => b.score - a.score);
              const chosen = candidates[0]?.node;
              const breadcrumb = [...document.querySelectorAll('nav a, [aria-label*="breadcrumb" i] a, [class*="breadcrumb" i] a')]
                .map(node => clean(node.innerText || node.textContent)).filter(Boolean);
              const updated = meta(['updated_at', 'updatedAt', 'update-time', 'dateModified', 'last-modified'])
                || document.querySelector('time[datetime]')?.getAttribute('datetime') || firstText(['.updated-at', '[class*="update" i]', '[class*="date" i]']);
              const effective = meta(['effective_at', 'effectiveAt', 'effective-date', 'validFrom'])
                || firstText(['.effective-at', '[class*="effective" i]', '[class*="valid-from" i]']);
              return {
                title: firstText(['h1', 'meta[property="og:title"]', 'title']),
                updatedAt: clean(updated),
                effectiveAt: clean(effective),
                breadcrumb,
                text: chosen ? rawTextOf(chosen) : '',
                html: includeHtml && chosen ? chosen.outerHTML : '',
                declaredHash: meta(['content_hash', 'contentHash', 'sha256']) || chosen?.getAttribute('data-content-hash') || ''
              };
            }""",
            {"contentSelectors": list(self.config.content_selectors), "includeHtml": include_html},
        )

    def scrape_rule(self, item: RuleIndexItem) -> RuleSnapshot:
        """访问规则正文并生成标准化文本、HTML 和 SHA-256 快照。"""

        if self.config.catalog_api_enabled():
            try:
                return self._snapshot_from_api_data(item, self._api_detail_for_item(item))
            except Exception as error:
                LOGGER.warning("[API DETAIL FALLBACK] %s: %s", item.url, error)
        self._goto(item.url)
        if self.config.catalog_api_enabled() and not self._has_rendered_rule_content():
            raise RuntimeError(f"规则 API 和 DOM 正文均不可用，拒绝写入: {item.url}")
        data = self._extract_page_data(include_html=True)
        return self._snapshot_from_page_data(item, data)

    def _snapshot_from_page_data(
        self, item: RuleIndexItem, data: Mapping[str, Any]
    ) -> RuleSnapshot:
        """将页面提取结果转换为统一快照对象。"""

        title = _clean_text(data.get("title")) or item.title or item.rule_slug
        content_text = str(data.get("text") or "").strip()
        content_html = str(data.get("html") or "").strip()
        if not content_text:
            raise ValueError(f"规则正文为空: {item.url}")
        updated = _date_like(str(data.get("updatedAt") or "")) or item.updated_at
        effective = _date_like(str(data.get("effectiveAt") or ""))
        return RuleSnapshot(
            platform=self.config.platform,
            rule_slug=item.rule_slug,
            title=title,
            category_path=item.category_path or tuple(_clean_text(v) for v in data.get("breadcrumb", []) if _clean_text(v)),
            url=self.page.url or item.url,
            version_date=updated or _now_iso(),
            content_text=content_text,
            content_html=content_html,
            content_hash=_sha256(content_text),
            scraped_at=_now_iso(),
            source_updated_at=updated,
            effective_date=effective,
        )

    def probe_rule(self, item: RuleIndexItem) -> RuleProbe:
        """在目录没有更新时间时优先读取元数据，必要时才解析正文。

        页面声明 ``content_hash``/``sha256`` 时只读取该元数据即可完成轻量比对；
        没有声明式指纹时才生成正文快照，并把该快照返回给编排层复用，避免二次
        请求同一页面。
        """

        if self.config.catalog_api_enabled():
            try:
                snapshot = self._snapshot_from_api_data(
                    item, self._api_detail_for_item(item)
                )
                return RuleProbe(
                    updated_at=snapshot.source_updated_at,
                    content_hash=snapshot.content_hash,
                    snapshot=snapshot,
                )
            except Exception as error:
                LOGGER.warning("[API PROBE FALLBACK] %s: %s", item.url, error)

        self._goto(item.url)
        if self.config.catalog_api_enabled() and not self._has_rendered_rule_content():
            raise RuntimeError(f"规则 API 和 DOM 探针正文均不可用: {item.url}")
        metadata = self.page.evaluate(
            """() => {
              const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
              const readMeta = names => {
                for (const name of names) {
                  const node = document.querySelector(`meta[name="${name}"], meta[property="${name}"]`);
                  if (node?.content) return clean(node.content);
                }
                return '';
              };
              const nodeHash = document.querySelector('[data-content-hash], [data-sha256]');
              const time = document.querySelector('time[datetime]');
              return {
                updatedAt: readMeta(['updated_at', 'updatedAt', 'update-time', 'dateModified', 'last-modified'])
                  || time?.getAttribute('datetime') || '',
                declaredHash: readMeta(['content_hash', 'contentHash', 'sha256'])
                  || nodeHash?.getAttribute('data-content-hash') || nodeHash?.getAttribute('data-sha256') || ''
              };
            }"""
        )
        declared_hash = _clean_text(metadata.get("declaredHash")).lower()
        declared_hash = re.sub(r"^sha-?256\s*[:=]\s*", "", declared_hash)
        if not re.fullmatch(r"[0-9a-f]{64}", declared_hash):
            declared_hash = ""
        updated = _date_like(str(metadata.get("updatedAt") or "")) or item.updated_at
        if declared_hash:
            return RuleProbe(updated_at=updated, content_hash=declared_hash)

        data = self._extract_page_data(include_html=True)
        snapshot = self._snapshot_from_page_data(item, data)
        return RuleProbe(
            updated_at=snapshot.source_updated_at,
            content_hash=snapshot.content_hash,
            snapshot=snapshot,
        )

    def save_catalog_json(self, items: Iterable[RuleIndexItem], path: str | Path) -> None:
        """按显式路径保存目录调试快照，不自动创建平台硬编码目录。"""

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


# 兼容任务初始命名，同时保留可扩展的通用类名。
VoghionRuleScraper = RuleScraper


__all__ = [
    "DEFAULT_PLATFORM",
    "DEFAULT_RULE_PATTERN",
    "DEFAULT_START_URL",
    "PageBlockedError",
    "PlatformConfig",
    "RuleIndexItem",
    "RuleProbe",
    "RuleScraper",
    "RuleSnapshot",
    "VoghionRuleScraper",
]
