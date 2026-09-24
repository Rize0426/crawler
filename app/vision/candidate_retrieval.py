"""单图与批次共用的检索意图及候选资格规则。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from app.domain.contracts import ImageTextLanguage
from app.product_sources import source_route_for_language


@dataclass(frozen=True)
class RetrievalIntent:
    """按字段分类保存检索意图，避免把必须词、同义词和排除词混为一组。"""

    category_hypotheses: tuple[str, ...] = ()
    must_have_terms: tuple[str, ...] = ()
    optional_terms: tuple[str, ...] = ()
    hard_exclusions: tuple[str, ...] = ()
    approximate_reference_categories: tuple[str, ...] = ()
    core_queries: tuple[str, ...] = ()
    synonym_queries: tuple[str, ...] = ()
    scenario_queries: tuple[str, ...] = ()
    language: ImageTextLanguage = ImageTextLanguage.EN

    @classmethod
    def from_description(
        cls, description: dict[str, Any], language: ImageTextLanguage | str,
    ) -> "RetrievalIntent":
        """把单图视觉描述映射到统一检索意图契约。"""

        language = ImageTextLanguage(language)
        route = source_route_for_language(language)

        def values(key: str) -> tuple[str, ...]:
            raw = description.get(key)
            if isinstance(raw, list):
                return tuple(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
            return ()

        core = str(description.get(route.search_keyword_field) or "").strip()
        categories = (str(description.get(route.title_field) or "").strip(),)
        synonyms = values(route.exact_queries_field) + values(f"search_queries_{'zh' if language == ImageTextLanguage.ZH_CN else 'en'}")
        scenarios = values(route.reference_queries_field)
        return cls(
            category_hypotheses=tuple(item for item in categories if item),
            must_have_terms=values(route.must_have_terms_field),
            hard_exclusions=values(route.hard_exclusions_field),
            approximate_reference_categories=values(route.reference_queries_field),
            core_queries=(core,) if core else (),
            synonym_queries=synonyms,
            scenario_queries=scenarios,
            language=language,
        )

    @classmethod
    def from_listing(
        cls, core_phrase: str, title: str, search_terms: str = "",
        language: ImageTextLanguage | str = ImageTextLanguage.EN,
    ) -> "RetrievalIntent":
        """把批次标题和搜索词建议映射到同一检索契约。"""

        language = ImageTextLanguage(language)
        core = str(core_phrase or "").strip()
        qualifiers = tuple(
            part.strip() for part in re.split(r"[,，|;；：:]", str(title or ""))
            if part.strip() and part.strip().lower() != core.lower()
        )
        terms = tuple(
            part.strip() for part in re.split(r"[,，|;；\s]+", str(search_terms or ""))
            if part.strip()
        )
        return cls(
            category_hypotheses=tuple(item for item in (core, *qualifiers[:2]) if item),
            must_have_terms=tuple(re.findall(r"[\u3400-\u9fff]{2,}|[a-z0-9]+", core.lower())),
            optional_terms=terms,
            core_queries=(core,) if core else (),
            synonym_queries=qualifiers[:2],
            scenario_queries=(str(search_terms).strip(),) if str(search_terms or "").strip() else (),
            language=language,
        )

    def queries(self, limit: int = 12) -> list[str]:
        """按核心、同义、场景顺序去重，并补充连字符归一查询。"""

        result: list[str] = []
        for query in (*self.core_queries, *self.synonym_queries, *self.scenario_queries):
            query = str(query).strip()
            if not query or "best seller" in query.lower():
                continue
            result.extend((query, query.replace("-", " ")))
        return list(dict.fromkeys(item for item in result if item))[:limit]


def candidate_text(raw: dict[str, Any]) -> str:
    """汇总商品文本证据，供所有数据源执行同一排除和相关性判断。"""

    categories = raw.get("categories")
    category_text = " ".join(str(item) for item in categories if item) if isinstance(categories, list) else ""
    bullets = raw.get("bullet_points")
    bullet_text = " ".join(str(item) for item in bullets if item) if isinstance(bullets, list) else ""
    return " ".join((
        str(raw.get("title") or ""), str(raw.get("summary") or ""),
        str(raw.get("bullet_text") or ""), bullet_text,
        str(raw.get("description") or ""), category_text,
    )).lower().replace("-", " ")


def candidate_relevance_score(raw: dict[str, Any], intent: RetrievalIntent) -> float:
    """返回候选对全部查询层级的最高词元覆盖率。"""

    text = candidate_text(raw)
    if intent.language == ImageTextLanguage.ZH_CN:
        compact = re.sub(r"\s+", "", text)
        token_pattern = r"[\u3400-\u9fff]{2,}"

        def matched(token: str) -> bool:
            return token in compact
    else:
        token_pattern = r"[a-z0-9]+"

        def matched(token: str) -> bool:
            return bool(re.search(rf"\b{re.escape(token)}\b", text))

    scores = []
    for query in intent.queries():
        tokens = list(dict.fromkeys(re.findall(token_pattern, query.lower())))
        if tokens:
            scores.append(sum(matched(token) for token in tokens) / len(tokens))
    if intent.must_have_terms:
        tokens = [token.lower() for token in intent.must_have_terms]
        scores.append(sum(matched(token) for token in tokens) / len(tokens))
    return max(scores, default=0.0)


def candidate_is_eligible(
    raw: dict[str, Any], intent: RetrievalIntent, *, minimum_score: float = 0.5,
    strict_match: Callable[[dict[str, Any], str], bool] | None = None,
) -> bool:
    """硬排除优先；严格同类或最低词元覆盖候选均可进入后续复核。"""

    text = candidate_text(raw)
    if any(term.strip().lower() in text for term in intent.hard_exclusions if term.strip()):
        return False
    anchor_queries = tuple(dict.fromkeys((
        *intent.core_queries,
        *intent.category_hypotheses,
        *intent.synonym_queries,
    )))
    if strict_match and any(
        strict_match(raw, query)
        for query in anchor_queries
        if len(re.findall(
            r"[\u3400-\u9fff]{2,}" if intent.language == ImageTextLanguage.ZH_CN else r"[a-z0-9]+",
            query.lower(),
        )) >= 2
    ):
        return True
    anchored = RetrievalIntent(
        must_have_terms=intent.must_have_terms,
        core_queries=anchor_queries,
        language=intent.language,
    )
    return candidate_relevance_score(raw, anchored) >= minimum_score
