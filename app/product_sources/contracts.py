"""定义商品采集适配器共用的请求、结果与审计契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


TOP_PRODUCT_COUNT = 10
BROWSER_SEARCH_QUERY_LIMIT = 2
BROWSER_SEARCH_PAGES_PER_QUERY = 2
MAX_SEARCH_PAGE_REQUESTS = 5
MAX_DETAIL_ENRICHMENT_COUNT = TOP_PRODUCT_COUNT
SEARCH_CANDIDATES_PER_PAGE = 5


class ProductSourceKind(StrEnum):
    """受支持的公开商品数据源。"""

    AMAZON = "amazon"
    TAOBAO = "taobao"


class CollectionOperation(StrEnum):
    """区分搜索页采集与详情页补全，便于统一记录审计。"""

    SEARCH = "search"
    DETAIL = "detail"


def _normalized_queries(values: tuple[str, ...]) -> tuple[str, ...]:
    """清理空查询并保留首次出现顺序。"""

    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


@dataclass(frozen=True, slots=True)
class ProductSearchRequest:
    """数据源搜索页需要的最小输入。"""

    queries: tuple[str, ...]
    output_dir: Path
    pages: int = 1
    headed: bool = False
    limit: int = TOP_PRODUCT_COUNT
    per_page_limit: int = SEARCH_CANDIDATES_PER_PAGE

    def __post_init__(self) -> None:
        queries = _normalized_queries(self.queries)
        if not queries:
            raise ValueError("商品搜索至少需要一个非空检索词")
        if self.pages < 1:
            raise ValueError("商品搜索页数必须大于或等于 1")
        requested_pages = len(queries) * self.pages
        if requested_pages > MAX_SEARCH_PAGE_REQUESTS:
            raise ValueError(
                f"商品搜索单次最多请求 {MAX_SEARCH_PAGE_REQUESTS} 页，"
                f"当前为 {len(queries)} 个关键词 x {self.pages} 页 = {requested_pages} 页"
            )
        if not 1 <= self.limit <= TOP_PRODUCT_COUNT:
            raise ValueError(f"商品搜索候选目标必须介于 1 和 {TOP_PRODUCT_COUNT} 之间")
        if not 1 <= self.per_page_limit <= self.limit:
            raise ValueError("商品搜索每页候选上限必须大于 0 且不超过候选目标")
        object.__setattr__(self, "queries", queries)
        object.__setattr__(self, "output_dir", Path(self.output_dir))


@dataclass(frozen=True, slots=True)
class ProductDetailRequest:
    """数据源详情页补全需要的候选记录和抓取上限。"""

    records: tuple[dict[str, Any], ...]
    output_dir: Path
    limit: int = 1
    headed: bool = False

    def __post_init__(self) -> None:
        if not self.records:
            raise ValueError("详情页补全至少需要一条候选记录")
        if self.limit < 1:
            raise ValueError("详情页补全数量必须大于或等于 1")
        if self.limit > MAX_DETAIL_ENRICHMENT_COUNT:
            raise ValueError(f"详情页补全单次最多处理 {MAX_DETAIL_ENRICHMENT_COUNT} 个商品")
        if not all(isinstance(record, dict) for record in self.records):
            raise TypeError("详情页候选记录必须是字典")
        object.__setattr__(self, "output_dir", Path(self.output_dir))


@dataclass(frozen=True, slots=True)
class ProductCollectionResult:
    """统一返回可由 ``normalize_product`` 消费的记录和脱敏审计。"""

    source: ProductSourceKind
    operation: CollectionOperation
    records: list[dict[str, Any]]
    audit: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not all(isinstance(record, dict) for record in self.records):
            raise TypeError("商品采集结果必须是字典列表")
        normalized_audit = {
            **self.audit,
            "source": self.source.value,
            "operation": self.operation.value,
            "record_count": len(self.records),
        }
        object.__setattr__(self, "audit", normalized_audit)


@runtime_checkable
class ProductSourceAdapter(Protocol):
    """Amazon 与淘宝适配器必须实现的最小接口。"""

    kind: ProductSourceKind

    def collect_candidates(self, request: ProductSearchRequest) -> ProductCollectionResult:
        """从搜索页采集候选商品。"""

    def enrich_details(self, request: ProductDetailRequest) -> ProductCollectionResult:
        """从详情页补全指定候选的图片和公开字段。"""

    def normalize_image_url(self, url: str) -> str:
        """把平台缩略图地址转换为适合下载的原图地址。"""
