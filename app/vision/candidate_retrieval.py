"""单图与批次共用的检索意图及候选资格规则。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from app.domain.contracts import ImageTextLanguage
from app.product_sources import source_route_for_language


def reference_search_queries(
    queries: list[str], subtitle: str = "", *, core_phrase: str = "",
    alternate_queries: list[str] | None = None, limit: int = 2,
) -> list[str]:
    """Reserve one bounded query for an alternate product phrase, keeping the core first."""
    ordered = [core_phrase or next(iter(queries), ""), subtitle, *(alternate_queries or []), *queries]
    unique: dict[str, str] = {}
    for query in ordered:
        query = " ".join(str(query or "").split())
        if query:
            unique.setdefault(query.casefold(), query)
    return list(unique.values())[:max(0, limit)]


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


def query_tokens(value: str, language: ImageTextLanguage | str) -> list[str]:
    """按检索语言提取稳定词元；中文长串按二字词组拆分，避免整句硬匹配。"""

    language = ImageTextLanguage(language)
    if language != ImageTextLanguage.ZH_CN:
        return list(dict.fromkeys(re.findall(r"[a-z0-9]+", value.lower().replace("-", " "))))

    tokens: list[str] = []
    for run in re.findall(r"[\u3400-\u9fff]+", value):
        if len(run) <= 2:
            tokens.append(run)
            continue
        tokens.extend(run[index:index + 2] for index in range(0, len(run) - 1, 2))
        if len(run) % 2:
            tokens.append(run[-2:])
    return list(dict.fromkeys(tokens))


def candidate_relevance_score(raw: dict[str, Any], intent: RetrievalIntent) -> float:
    """返回候选对全部查询层级的最高词元覆盖率。"""

    text = candidate_text(raw)
    if intent.language == ImageTextLanguage.ZH_CN:
        compact = re.sub(r"\s+", "", text)

        def matched(token: str) -> bool:
            return token in compact
    else:
        def matched(token: str) -> bool:
            return bool(re.search(rf"\b{re.escape(token)}\b", text))

    scores = []
    for query in intent.queries():
        tokens = query_tokens(query, intent.language)
        if tokens:
            scores.append(sum(matched(token) for token in tokens) / len(tokens))
    if intent.must_have_terms:
        tokens = list(dict.fromkeys(
            token
            for value in intent.must_have_terms
            for token in query_tokens(value, intent.language)
        ))
        scores.append(sum(matched(token) for token in tokens) / len(tokens))
    return max(scores, default=0.0)


def candidate_eligibility_decision(
    raw: dict[str, Any], intent: RetrievalIntent, *, minimum_score: float = 0.5,
    strict_match: Callable[[dict[str, Any], str], bool] | None = None,
    allow_discovery_fallback: bool = False,
) -> dict[str, Any]:
    """返回候选资格和证据，供短名单及拒绝审计复用。"""

    text = candidate_text(raw)
    exclusions = [
        term.strip() for term in intent.hard_exclusions
        if term.strip() and term.strip().lower() in text
    ]
    relevance_score = candidate_relevance_score(raw, intent)
    discoveries = raw.get("discoveries")
    positions = [
        int(item.get("position") or 999)
        for item in discoveries
        if isinstance(item, dict)
    ] if isinstance(discoveries, list) else []
    best_position = min(positions) if positions else None
    anchor_queries = tuple(dict.fromkeys((
        *intent.core_queries,
        *intent.category_hypotheses,
        *intent.synonym_queries,
    )))
    strict_queries = [
        query for query in anchor_queries
        if strict_match
        and len(query_tokens(query, intent.language)) >= 2
        and strict_match(raw, query)
    ]

    if exclusions:
        eligible = False
        reason = "hard_exclusion"
    elif strict_queries:
        eligible = True
        reason = "strict_match"
    elif relevance_score >= minimum_score:
        eligible = True
        reason = "token_relevance"
    elif allow_discovery_fallback and best_position is not None and best_position <= 20:
        # 搜索前排本身是召回证据；只放行到后续语义复核，不能直接成为 Top1。
        eligible = True
        reason = "search_discovery_fallback"
    else:
        eligible = False
        reason = "insufficient_relevance"

    return {
        "eligible": eligible,
        "reason": reason,
        "minimum_score": minimum_score,
        "relevance_score": round(relevance_score, 6),
        "strict_queries": strict_queries,
        "matched_hard_exclusions": exclusions,
        "best_discovery_position": best_position,
    }


def candidate_is_eligible(
    raw: dict[str, Any], intent: RetrievalIntent, *, minimum_score: float = 0.5,
    strict_match: Callable[[dict[str, Any], str], bool] | None = None,
    allow_discovery_fallback: bool = False,
) -> bool:
    """硬排除优先；严格同类或最低词元覆盖候选均可进入后续复核。"""

    return bool(candidate_eligibility_decision(
        raw,
        intent,
        minimum_score=minimum_score,
        strict_match=strict_match,
        allow_discovery_fallback=allow_discovery_fallback,
    )["eligible"])
