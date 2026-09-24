"""选择商品数据源及其检索语言、视觉描述字段。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from app.domain.contracts import ImageTextLanguage
from app.product_sources.contracts import ProductSourceAdapter, ProductSourceKind


@dataclass(frozen=True, slots=True)
class ProductSourceRoute:
    """描述一个平台对应的检索语言及结构化描述字段。"""

    language: ImageTextLanguage
    source: ProductSourceKind
    title_field: str
    search_keyword_field: str
    product_description_field: str
    exact_queries_field: str
    reference_queries_field: str
    must_have_terms_field: str
    hard_exclusions_field: str

    @property
    def query_fields(self) -> tuple[str, ...]:
        """返回按优先级读取的单值与多值检索字段。"""

        return (
            self.search_keyword_field,
            self.exact_queries_field,
            self.reference_queries_field,
        )


_SOURCE_ROUTES = {
    ProductSourceKind.AMAZON: ProductSourceRoute(
        language=ImageTextLanguage.EN,
        source=ProductSourceKind.AMAZON,
        title_field="product_title_en",
        search_keyword_field="search_keyword_en",
        product_description_field="product_description_en",
        exact_queries_field="exact_search_queries_en",
        reference_queries_field="reference_search_queries_en",
        must_have_terms_field="must_have_terms_en",
        hard_exclusions_field="hard_exclusions_en",
    ),
    ProductSourceKind.TAOBAO: ProductSourceRoute(
        language=ImageTextLanguage.ZH_CN,
        source=ProductSourceKind.TAOBAO,
        title_field="product_title_zh",
        search_keyword_field="search_keyword_zh",
        product_description_field="product_description_zh",
        exact_queries_field="exact_search_queries_zh",
        reference_queries_field="reference_search_queries_zh",
        must_have_terms_field="must_have_terms_zh",
        hard_exclusions_field="hard_exclusions_zh",
    ),
}

_DEFAULT_SOURCE_BY_LANGUAGE = {
    ImageTextLanguage.EN: ProductSourceKind.AMAZON,
    ImageTextLanguage.ZH_CN: ProductSourceKind.TAOBAO,
}


def source_route_for_source(source: ProductSourceKind | str) -> ProductSourceRoute:
    """按显式商品来源返回检索路由；文案语言不得改变抓取平台。"""

    return _SOURCE_ROUTES[ProductSourceKind(source)]


def source_route_for_language(language: ImageTextLanguage | str) -> ProductSourceRoute:
    """保留旧调用方按语言选择默认来源的兼容入口。"""

    return source_route_for_source(_DEFAULT_SOURCE_BY_LANGUAGE[ImageTextLanguage(language)])


def adapter_for_language(
    language: ImageTextLanguage | str,
    adapters: Mapping[ProductSourceKind, ProductSourceAdapter],
) -> ProductSourceAdapter:
    """从显式注册表选择适配器，缺失时立即终止而不静默跨平台回退。"""

    route = source_route_for_language(language)
    try:
        adapter = adapters[route.source]
    except KeyError as error:
        raise LookupError(f"未注册商品数据源适配器：{route.source.value}") from error
    if adapter.kind != route.source:
        raise ValueError(
            f"商品数据源适配器注册键 {route.source.value} 与实现 {adapter.kind.value} 不一致"
        )
    return adapter
