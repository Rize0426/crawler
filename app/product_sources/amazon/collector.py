"""Collect public Amazon US search and product detail data with local Chrome."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote_plus

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from app.product_sources.contracts import (
    MAX_DETAIL_ENRICHMENT_COUNT,
    MAX_SEARCH_PAGE_REQUESTS,
    TOP_PRODUCT_COUNT,
)


from app.paths import ROOT
SEARCH_RESULTS_PER_PAGE = 5
SEARCH_TIME_BUDGET_SECONDS = 90
NAVIGATION_TIMEOUT_MS = 20000
BROWSER_LAUNCH_TIMEOUT_MS = 30000
BROWSER_LAUNCH_ATTEMPTS = 2


def launch_browser(playwright, *, headed: bool, chrome_path: str | None, attempts: list[dict]):
    """Allow one cold-start retry without retrying missing binaries or other launch errors."""
    options = {"headless": not headed, "timeout": BROWSER_LAUNCH_TIMEOUT_MS}
    if chrome_path:
        options["executable_path"] = chrome_path
    for number in range(1, BROWSER_LAUNCH_ATTEMPTS + 1):
        started = time.monotonic()
        attempt = {"attempt": number, "timeout_ms": BROWSER_LAUNCH_TIMEOUT_MS}
        attempts.append(attempt)
        try:
            browser = playwright.chromium.launch(**options)
        except Exception as error:
            attempt.update({
                "status": "timeout" if isinstance(error, PlaywrightTimeoutError) else "failed",
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "error": str(error)[:1500],
            })
            if not isinstance(error, PlaywrightTimeoutError) or number == BROWSER_LAUNCH_ATTEMPTS:
                raise
        else:
            attempt.update({"status": "success", "elapsed_seconds": round(time.monotonic() - started, 3)})
            return browser


def find_chrome() -> str | None:
    """Find Chrome without assuming a specific drive, user, or installation layout."""

    configured = os.environ.get("AMAZON_CHROME_PATH", "").strip().strip('"')
    candidates = [Path(configured)] if configured else []
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(variable, "")
        if base:
            candidates.append(Path(base) / "Google/Chrome/Application/chrome.exe")
    discovered = shutil.which("chrome") or shutil.which("chrome.exe")
    if discovered:
        candidates.append(Path(discovered))
    return next((str(path) for path in candidates if path and path.is_file()), None)


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def compact_number(value: str) -> int:
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KMB]?)", (value or "").replace(",", ""), re.I)
    if not match:
        return 0
    return int(float(match.group(1)) * {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[match.group(2).upper()])


def parse_search_page(page, query: str, page_number: int) -> list[dict]:
    cards = page.locator("div[data-asin]:has(h2)").evaluate_all(
        """elements => elements.map(card => ({
            asin: card.getAttribute('data-asin') || '',
            title: card.querySelector('h2')?.textContent || '',
            href: card.querySelector('h2')?.closest('a')?.getAttribute('href') || '',
            text: card.innerText || '',
            image: card.querySelector('img')?.getAttribute('src') || '',
            sponsored: /Sponsored/i.test(card.innerText || '')
        }))"""
    )
    products = []
    for index, card in enumerate(cards):
        asin = card["asin"].strip()
        title = clean_text(card["title"])
        if len(asin) != 10 or not title:
            continue
        text = clean_text(card["text"])
        rating = re.search(r"([0-5](?:\.\d)?)\s*(?:out of 5 stars|颗星)", text, re.I)
        reviews = re.search(r"(?:stars\s*\(|\()([0-9,.KMB]+)\)?", text, re.I)
        bought = re.search(r"([0-9,.]+\s*[KMB]?\+?)\s*(?:bought|顾客购买|人购买|购买)", text, re.I)
        pricing = re.search(r"(\$[0-9,.]+|JP¥[0-9,.]+)", text)
        standard_url = f"https://www.amazon.com/dp/{asin}?language=en_US"
        products.append(
            {
                "id": asin, "parent_asin": "", "title": title,
                "url": standard_url,
                "brand": "", "bought": bought.group(1) if bought else "",
                "rating": float(rating.group(1)) if rating else 0,
                "commentCount": compact_number(reviews.group(1)) if reviews else 0,
                "pricing": pricing.group(1) if pricing else "",
                "availability": "", "bsr": "", "categories": [], "bullet_points": [],
                "description": "", "aplus_text": "", "attributes": {}, "variants": [],
                "summary": text[:1500],
                "designExtension": {"design_pictures": [card["image"]] if card["image"] else []},
                "sponsored": bool(card["sponsored"]),
                "discoveries": [{"query": query, "page": page_number, "position": index + 1}],
                "detail_status": "not_attempted", "scraped_at": datetime.now().astimezone().isoformat(),
            }
        )
    return products


def _load_amazon_detail_content(page) -> None:
    """逐屏加载当前 Amazon 商品图库与详情内容中的懒加载图片。"""

    for _ in range(8):
        page.mouse.wheel(0, 900)
        page.wait_for_timeout(600)


def merge_candidate(existing: dict, incoming: dict) -> None:
    existing["discoveries"].extend(incoming["discoveries"])
    existing["sponsored"] = existing["sponsored"] or incoming["sponsored"]


def detail_snapshot(page) -> dict:
    return page.evaluate(
        r"""() => {
          const cleanNodeText = node => {
            if (!node) return '';
            const clone = node.cloneNode(true);
            clone.querySelectorAll('script, style, noscript, .a-modal, [class*="modal"], [id*="modal"], #pricingFeedback_modal-content').forEach(el => el.remove());
            return clone.textContent?.replace(/\s+/g, ' ').trim() || '';
          };
          const text = selector => cleanNodeText(document.querySelector(selector));
          const texts = selector => [...document.querySelectorAll(selector)].map(el => cleanNodeText(el)).filter(Boolean);
          const firstTexts = selectors => {
            for (const selector of selectors) {
              const values = texts(selector);
              if (values.length) return values;
            }
            return [];
          };
          const landing = document.querySelector('#landingImage');
          let dynamicImages = [];
          try { dynamicImages = Object.keys(JSON.parse(landing?.getAttribute('data-a-dynamic-image') || '{}')); } catch (_) {}
          const images = [];
          const seenImages = new Set();
          const addImage = value => {
            for (const part of String(value || '').split(',')) {
              const url = part.trim().replace(/\s+\d+(?:\.\d+)?[wx]$/i, '');
              if (/^https?:\/\//i.test(url) && !seenImages.has(url)) {
                seenImages.add(url);
                images.push(url);
              }
            }
          };
          const addImageNode = node => {
            for (const attribute of [
              'data-old-hires', 'data-a-hi-res-src', 'data-a-dynamic-image',
              'data-src', 'srcset', 'src'
            ]) {
              const value = node.getAttribute?.(attribute);
              if (attribute === 'data-a-dynamic-image') {
                try {
                  const dimensions = JSON.parse(value || '{}');
                  Object.entries(dimensions)
                    .sort((left, right) => (right[1]?.[0] * right[1]?.[1]) - (left[1]?.[0] * left[1]?.[1]))
                    .forEach(([url]) => addImage(url));
                } catch (_) {}
              } else {
                addImage(value);
              }
            }
            addImage(node.currentSrc);
          };
          if (landing) addImageNode(landing);
          dynamicImages.forEach(addImage);
          document.querySelectorAll('#altImages img, #imageBlock_feature_div img').forEach(addImageNode);
          // A+ and product description images belong to this ASIN; do not collect page-wide recommendations.
          document.querySelectorAll(
            '#aplus img, #aplus_feature_div img, #dpx-aplus-product-description_feature_div img, ' +
            '#productDescription img, #productDescription_feature_div img, [data-feature-name="aplus"] img'
          ).forEach(addImageNode);
          const variantNodes = [...document.querySelectorAll('#twister_feature_div [data-defaultasin], #twister_feature_div [data-asin]')];
          
          // BSR direct detection
          let directBsr = cleanNodeText(document.querySelector('#SalesRank'));
          if (!directBsr) {
            for (const el of document.querySelectorAll('#productDetails tr, #prodDetails tr, #detailBullets_feature_div li')) {
              const t = cleanNodeText(el);
              if (t.includes('Best Sellers Rank')) {
                directBsr = t;
                break;
              }
            }
          }

          const rawBullets = firstTexts([
            '#feature-bullets ul li span.a-list-item',
            '#feature-bullets li span.a-list-item',
            '#productFactsDesktopExpander h3.product-facts-title + ul li span.a-list-item',
            '#productFactsDesktopExpander ul li span.a-list-item',
            '#productFactsDesktop_feature_div ul li span.a-list-item',
            '#featurebullets_feature_div li span.a-list-item'
          ]);
          const bullets = rawBullets.filter(b => !/^(about this item|see more|read more|read less)$/i.test(b.trim()));

          return {
            title: text('#productTitle'),
            byline: text('#bylineInfo'),
            bullets: bullets,
            description: text('#productDescription') || text('#productDescription_feature_div'),
            aplus: text('#aplus') || text('#aplus_feature_div') || text('#dpx-aplus-product-description_feature_div'),
            price: text('.a-price .a-offscreen') || text('#priceblock_ourprice') || text('#priceblock_dealprice'),
            rating: document.querySelector('#acrPopover')?.getAttribute('title') || text('#acrPopover'),
            reviews: text('#acrCustomerReviewText'),
            bought: text('#social-proofing-faceout-title-tk_bought') || text('#socialProofingAsinFaceout_feature_div'),
            availability: text('#availability > span') || text('#availability .a-color-success') || text('#availability .a-color-price'),
            categories: firstTexts([
              '#wayfinding-breadcrumbs_feature_div li a',
              '#wayfinding-breadcrumbs_container li a'
            ]),
            images,
            detailsText: [text('#detailBullets_feature_div'), text('#productDetails'), text('#prodDetails'), text('#productDetails_detailBullets_sections1'), text('#productDetails_techSpec_section_1')].filter(Boolean).join(' '),
            directBsr: directBsr,
            attributes: [...document.querySelectorAll('#productFactsDesktopExpander .product-facts-detail, #productDetails tr, #prodDetails tr, #detailBullets_feature_div li')].map(row => {
              const label = cleanNodeText(row.querySelector('th, .a-col-left, .a-text-bold'))?.replace(/[:\s]+$/g, '').trim() || '';
              const value = cleanNodeText(row.querySelector('td, .a-col-right')) || '';
              return {label, value};
            }).filter(item => item.label && item.value && !item.value.includes('function(') && !item.value.includes('var ')),
            variants: variantNodes.map(e => ({asin: e.getAttribute('data-defaultasin') || e.getAttribute('data-asin') || '', label: e.getAttribute('title') || cleanNodeText(e)})).filter(v => v.asin),
            html: document.documentElement.outerHTML
          };
        }"""
    )


def enrich_detail(page, product: dict, issues: list[dict], snapshot_dir: Path | None) -> bool:
    asin = product["id"]
    product["detail_status"] = "attempted"
    if not product.get("url"):
        product["detail_status"] = "missing_url"
        issues.append({"stage": "detail", "asin": asin, "issue": "missing_url"})
        return False
    try:
        page.goto(product["url"], wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        if "captcha" in page.url.lower() or "robot" in page.title().lower():
            product["detail_status"] = "captcha_or_robot_page"
            issues.append({"stage": "detail", "asin": asin, "issue": "captcha_or_robot_page"})
            return False
        _load_amazon_detail_content(page)
        data = detail_snapshot(page)
        html = data.pop("html", "")
        if snapshot_dir:
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            (snapshot_dir / f"{asin}.html").write_text(html, encoding="utf-8")
        product["title"] = clean_text(data["title"]) or product["title"]
        product["brand"] = re.sub(r"^(Visit the |Brand: |Store: )| Store$", "", clean_text(data["byline"]), flags=re.I)
        product["bullet_points"] = [clean_text(value) for value in data["bullets"] if clean_text(value)]
        product["description"] = clean_text(data["description"])
        product["aplus_text"] = clean_text(data["aplus"])
        product["summary"] = "\n".join(product["bullet_points"]) or product["summary"]
        product["pricing"] = clean_text(data["price"]) or product["pricing"]
        rating = re.search(r"([0-5](?:\.\d)?)", data["rating"] or "")
        reviews = re.search(r"([0-9,.KMB]+)", data["reviews"] or "", re.I)
        if rating:
            product["rating"] = float(rating.group(1))
        if reviews:
            product["commentCount"] = compact_number(reviews.group(1))
        product["bought"] = clean_text(data["bought"]) or product["bought"]
        product["availability"] = clean_text(data["availability"])
        product["categories"] = [clean_text(value) for value in data["categories"]]
        product["variants"] = list({item["asin"]: item for item in data["variants"]}.values())
        if data["images"]:
            existing_images = product.get("designExtension", {}).get("design_pictures", [])
            product["designExtension"] = {
                "design_pictures": list(dict.fromkeys([*existing_images, *data["images"]]))[:20]
            }
        details_text = clean_text(data["detailsText"])
        product["attributes"] = {
            clean_text(item["label"]): clean_text(item["value"])
            for item in data["attributes"]
            if clean_text(item["label"]) and clean_text(item["value"])
        }
        product["attributes"]["details_text"] = details_text
        bsr = re.search(r"Best Sellers Rank\s*#?\s*([0-9,]+)[^#]*(?:in\s+)?([^#]+?)(?=#|$)", details_text, re.I)
        if bsr:
            product["bsr"] = clean_text(bsr.group(0))
        elif data.get("directBsr"):
            product["bsr"] = clean_text(data["directBsr"])
        else:
            product["bsr"] = ""
        parent = re.search(r'"parentAsin"\s*:\s*"([A-Z0-9]{10})"', html)
        product["parent_asin"] = parent.group(1) if parent else ""
        product["detail_status"] = "success"
        required = ["title", "url", "brand", "bullet_points", "pricing", "rating", "commentCount", "categories"]
        missing = [field for field in required if not product.get(field)]
        if missing:
            issues.append({"stage": "detail_quality", "asin": asin, "issue": "missing_fields", "fields": missing})
        return True
    except PlaywrightTimeoutError:
        product["detail_status"] = "timeout"
        issues.append({"stage": "detail", "asin": asin, "issue": "timeout"})
    except Exception as error:
        product["detail_status"] = "error"
        issues.append({"stage": "detail", "asin": asin, "issue": str(error)[:500]})
    return False


def completeness(products: list[dict], attempted: list[dict] | None) -> dict:
    fields = ["title", "url", "brand", "bullet_points", "description", "aplus_text", "pricing", "rating", "commentCount", "bought", "availability", "bsr", "categories", "designExtension"]
    base = products if attempted is None else attempted
    values = {}
    for field in fields:
        present = sum(bool(item.get(field)) for item in base)
        values[field] = {"present": present, "rate": round(present / len(base), 4) if base else 0}
    return {"population": "all_search_results" if attempted is None else "detail_attempted", "records": len(base), "fields": values}


def collect_amazon(
    *,
    queries: list[str],
    pages: int,
    details: int,
    headed: bool,
    save_html: bool,
    delay_ms: int,
    products: list[dict] | None = None,
    candidate_filter: Callable[[dict], bool] | None = None,
    checkpoint: Callable[[list[dict], dict], None] | None = None,
) -> tuple[list[dict], dict]:
    """Collect search results or enrich a caller-provided candidate list."""

    products_by_asin: dict[str, dict] = {
        str(item.get("id") or ""): item
        for item in (products or [])
        if str(item.get("id") or "")
    }
    issues: list[dict] = []
    started = datetime.now().astimezone()
    launch_attempts: list[dict] = []
    page_audits: list[dict] = []
    consecutive_failures = 0
    requested_page_count = len(queries) * pages if products is None else 0
    attempted_page_count = 0
    stop_reason = "detail_only" if products is not None else "search_completed"
    detail_requested = max(details, 0)
    detail_attempted_products: list[dict] = []
    chrome_path = find_chrome()
    with sync_playwright() as playwright:
        try:
            browser = launch_browser(
                playwright, headed=headed, chrome_path=chrome_path, attempts=launch_attempts,
            )
        except Exception:
            if checkpoint is not None:
                checkpoint(list(products_by_asin.values()), {
                    "started_at": started.isoformat(),
                    "finished_at": datetime.now().astimezone().isoformat(),
                    "mode": "detail_enrichment" if products is not None else "search",
                    "queries": queries, "attempted_page_count": 0,
                    "stop_reason": "browser_launch_failed",
                    "browser_launch_attempts": launch_attempts,
                    "issues": [{"stage": "browser_launch", "issue": launch_attempts[-1]["error"]}],
                })
            raise
        context = browser.new_context(
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        context.set_default_timeout(5000)
        started_clock = time.monotonic()
        if products is None:
            search_stopped = False
            # 先覆盖不同关键词的第一页，再进入深页，减少单关键词连续翻页。
            for page_number in range(1, pages + 1):
                for query in queries:
                    remaining = SEARCH_TIME_BUDGET_SECONDS - (time.monotonic() - started_clock)
                    if remaining <= 0:
                        stop_reason = "search_time_budget_reached"
                        search_stopped = True
                        break
                    if attempted_page_count >= MAX_SEARCH_PAGE_REQUESTS:
                        stop_reason = "search_page_limit_reached"
                        search_stopped = True
                        break
                    attempted_page_count += 1
                    url = "https://www.amazon.com/s?k=" + quote_plus(query) + (f"&page={page_number}" if page_number > 1 else "")
                    page_started = time.monotonic()
                    page_audit = {"query": query, "page": page_number, "status": "success"}
                    try:
                        response = page.goto(
                            url, wait_until="domcontentloaded",
                            timeout=min(NAVIGATION_TIMEOUT_MS, max(1, int(remaining * 1000))),
                        )
                        response_status = getattr(response, "status", None)
                        # Playwright exposes an integer status; ignore absent or malformed
                        # response objects (including unconfigured test doubles).
                        status = response_status if isinstance(response_status, int) else None
                        page_audit["http_status"] = status
                        page_audit["response_url"] = str(page.url)[:500]
                        if status in (429, 503):
                            headers = getattr(response, "headers", None)
                            if isinstance(headers, dict):
                                page_audit["response_headers"] = {
                                    key: str(headers[key])[:160]
                                    for key in ("retry-after", "server", "via", "x-amz-cf-id")
                                    if key in headers
                                }
                        if status is not None and status >= 400:
                            try:
                                page_audit["page_title"] = str(page.title())[:200]
                            except Exception:
                                pass
                            raise RuntimeError(f"Amazon 搜索返回 HTTP {status}，未获得有效搜索页面")
                        page_title = page.title().lower()
                        page_audit["page_title"] = page_title[:200]
                        if "captcha" in page.url.lower() or "robot" in page_title:
                            page_audit["status"] = "blocked"
                            issues.append({"stage": "search", "query": query, "page": page_number, "issue": "captcha_or_robot_page"})
                            stop_reason = "access_gate"
                            search_stopped = True
                            break
                        if "sorry! something went wrong" in page_title:
                            page_audit["response_error"] = "amazon_error_page"
                            raise RuntimeError("Amazon 搜索返回错误页面，未获得有效搜索结果")
                        found = parse_search_page(page, query, page_number)[:50 if candidate_filter else SEARCH_RESULTS_PER_PAGE]
                        consecutive_failures = 0
                        if not found:
                            issues.append({"stage": "search", "query": query, "page": page_number, "issue": "no_products"})
                        for item in found:
                            if item["id"] in products_by_asin:
                                merge_candidate(products_by_asin[item["id"]], item)
                            else:
                                products_by_asin[item["id"]] = item
                            if candidate_filter:
                                from app.pipeline.search import canonical_key
                                from app.product_utils import normalize_product

                                usable_count = len({
                                    canonical_key(record)
                                    for record in products_by_asin.values()
                                    if candidate_filter(record) and normalize_product(record).image_urls
                                })
                            else:
                                usable_count = len(products_by_asin)
                            if usable_count >= TOP_PRODUCT_COUNT:
                                stop_reason = "candidate_limit_reached"
                                search_stopped = True
                                break
                    except Exception as error:
                        page_audit["status"] = "failed"
                        page_audit["error"] = str(error)[:500]
                        issues.append({"stage": "search", "query": query, "page": page_number, "issue": str(error)[:500]})
                        consecutive_failures += 1
                        if (page_audit.get("http_status") or 0) >= 400:
                            stop_reason = "upstream_http_error"
                            search_stopped = True
                        elif page_audit.get("response_error"):
                            stop_reason = "upstream_error_page"
                            search_stopped = True
                        elif consecutive_failures >= 2:
                            stop_reason = "consecutive_navigation_failures"
                            search_stopped = True
                        else:
                            # A failed navigation can keep replacing the document; isolate the next attempt.
                            page.close(run_before_unload=False)
                            page = context.new_page()
                    finally:
                        page_audit["elapsed_seconds"] = round(time.monotonic() - page_started, 3)
                        page_audits.append(page_audit)
                        if checkpoint is not None:
                            checkpoint(list(products_by_asin.values()), {
                                "started_at": started.isoformat(),
                                "finished_at": datetime.now().astimezone().isoformat(),
                                "mode": "search", "queries": queries,
                                "attempted_page_count": attempted_page_count,
                                "stop_reason": stop_reason,
                                "page_audits": page_audits, "issues": issues,
                                "browser_launch_attempts": launch_attempts,
                            })
                    if search_stopped:
                        break
                    time.sleep(delay_ms / 1000)
                if search_stopped:
                    break
        if (
            stop_reason == "search_completed" and page_audits
            and all(item["status"] == "failed" for item in page_audits)
        ):
            stop_reason = "navigation_failed"
        collected = list(products_by_asin.values())
        detail_page = context.new_page() if detail_requested else None
        snapshots = ROOT / "output/browser-capture/html" if save_html else None
        detail_targets = collected[: min(detail_requested, MAX_DETAIL_ENRICHMENT_COUNT, len(collected))]
        detail_succeeded = 0
        for product in detail_targets:
            # 只有即将执行详情导航的商品才计入本轮实际尝试数。
            if product.get("url"):
                detail_attempted_products.append(product)
            detail_succeeded += int(enrich_detail(detail_page, product, issues, snapshots))
            time.sleep(delay_ms / 1000)
        browser.close()
    audit = {
        "started_at": started.isoformat(),
        "finished_at": datetime.now().astimezone().isoformat(),
        "mode": "detail_enrichment" if products is not None else "search",
        "queries": queries,
        "requested_page_count": requested_page_count,
        "attempted_page_count": attempted_page_count,
        "search_page_limit": MAX_SEARCH_PAGE_REQUESTS,
        "search_result_limit": TOP_PRODUCT_COUNT,
        "search_results_per_page": SEARCH_RESULTS_PER_PAGE,
        "stop_reason": stop_reason,
        "search_products": len(collected),
        "detail_requested": detail_requested,
        "detail_requested_count": detail_requested,
        "detail_planned": len(detail_targets),
        "detail_planned_count": len(detail_targets),
        "detail_limit": MAX_DETAIL_ENRICHMENT_COUNT,
        "detail_attempted": len(detail_attempted_products),
        "detail_attempted_count": len(detail_attempted_products),
        "detail_succeeded": detail_succeeded,
        "detail_succeeded_count": detail_succeeded,
        "detail_skipped_count": len(detail_targets) - len(detail_attempted_products),
        "issue_count": len(issues),
        "completeness": completeness(
            collected,
            detail_attempted_products if products is not None or detail_requested else None,
        ),
        "issues": issues,
        "page_audits": page_audits,
        "time_budget_seconds": SEARCH_TIME_BUDGET_SECONDS,
        "browser_launch_attempts": launch_attempts,
    }
    return collected, audit


def main() -> int:
    """Parse CLI options and run search or detail enrichment without product defaults."""

    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="output/browser-capture/raw_browser_products.json")
    parser.add_argument("--issues", default="output/browser-capture/browser_issues.json")
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--details", type=int, default=10)
    parser.add_argument("--query", action="append", dest="queries")
    parser.add_argument("--products-in", default="", help="Skip search and enrich products from this JSON array")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--save-html", action="store_true")
    parser.add_argument("--delay-ms", type=int, default=500)
    parser.add_argument("--eligibility-in", default="")
    args = parser.parse_args()
    source_products = None
    if args.products_in:
        source_path = Path(args.products_in)
        if not source_path.is_absolute():
            source_path = ROOT / source_path
        source_products = json.loads(source_path.read_text(encoding="utf-8-sig"))
        if not isinstance(source_products, list):
            raise SystemExit("--products-in must contain a JSON array")
    if source_products is None and not args.queries:
        parser.error("at least one --query is required when --products-in is not used")
    candidate_filter = None
    if args.eligibility_in:
        from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible
        from app.pipeline.search import strict_relevance

        eligibility = json.loads(Path(args.eligibility_in).read_text(encoding="utf-8"))
        seed_is_digital = bool(eligibility.pop("seed_is_digital", False))
        intent = RetrievalIntent(**eligibility)
        candidate_filter = lambda item: candidate_is_eligible(
            item, intent,
            strict_match=lambda record, query: strict_relevance(
                record, query, seed_is_digital=seed_is_digital, language=intent.language,
            ),
        )
    out = ROOT / args.out
    issue_path = ROOT / args.issues

    def checkpoint(records: list[dict], audit: dict) -> None:
        from app.io_utils import save_json

        save_json(out, records)
        save_json(issue_path, audit)

    products, audit = collect_amazon(
        queries=args.queries or [],
        pages=max(args.pages, 1),
        details=max(args.details, 0),
        headed=args.headed,
        save_html=args.save_html,
        delay_ms=max(args.delay_ms, 0),
        products=source_products,
        candidate_filter=candidate_filter,
        checkpoint=checkpoint,
    )
    out = ROOT / args.out
    issue_path = ROOT / args.issues
    checkpoint(products, audit)
    print(json.dumps({"products": len(products), "detail_attempted": audit["detail_attempted"], "detail_succeeded": audit["detail_succeeded"], "issues": audit["issue_count"], "out": str(out.resolve()), "issues_file": str(issue_path.resolve())}, ensure_ascii=False))
    return 0 if products else 1


if __name__ == "__main__":
    raise SystemExit(main())
