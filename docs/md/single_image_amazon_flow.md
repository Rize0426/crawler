# 单图生图（Amazon 源）核心流程说明

本文只说明单图生图中可复用的五个阶段：

> 识图 -> 爆品召回 -> 候选复核 -> Top1 详情图抓取 -> 三张参考图选择

代码入口是 `app/single_image_generation/workflow.py` 的
`run_single_image_generation()`；网页任务由
`app/single_image_generation/service.py` 的
`execute_single_image_job()` 复用同一组函数。本文以英文路由为例：
`source_route_for_language(ImageTextLanguage.EN)` 将数据源设为 Amazon，字段后缀为
`_en`。

## 1. 识图：把图片变成可检索契约

`describe_single_product_image()`（`app/importers/vision.py`）把本地图片编码为
data URL，通过 Responses API 发送 `input_image`，要求模型只返回 JSON。Amazon 路由要求的
关键字段为：

- `product_title_en`：用于标题相似度和审计；
- `search_keyword_en`：核心品类词；
- `product_description_en`：后续提示词使用的商品描述；
- `exact_search_queries_en`、`reference_search_queries_en`：精确词和放宽词；
- `must_have_terms_en`、`hard_exclusions_en`：召回加权词和硬排除词。

模型响应经过 `_json_object()` 和 `_normalize_description()` 校验；主模型失败时按
`vision_description_models()` 返回的顺序尝试备用模型。缺少 API 配置或模型全部失败时，
当前函数直接抛出异常，不会生成未经确认的检索词。

```python
route = source_route_for_language(ImageTextLanguage.EN)
description = describe_single_product_image(input_path, config, ImageTextLanguage.EN)
# description[route.search_keyword_field] == description["search_keyword_en"]
save_json(output_dir / "product_description.json", description)
```

输出：`product_description.json`。注意其中的视觉描述只是检索和提示词输入，代码在返回值
中明确标记“未经人工确认不得视为商品事实”。

## 2. 爆品召回：Amazon ES 优先，浏览器兜底

### 2.1 生成查询词

`_description_queries()` 合并核心关键词、精确查询、参考查询和兼容字段
`search_queries_en`，并同时加入连字符替换版本（如 `sci-fi` 和 `sci fi`），去重后最多
保留 12 个查询词。

### 2.2 ES 召回与去重

`collect_top_product()` 对 Amazon 路由逐个调用 `fetch_es_candidates(es_url, query)`。
ES 查询由 `run_pipeline.build_es_query()` 构建，检索字段及权重如下：

```python
{
    "multi_match": {
        "query": core_phrase,
        "fields": ["title^5", "summary^2", "categories", "product_information"],
        "operator": "and",
    }
}
```

返回记录由 `dedupe_products()` 按 `parent_asin` 优先、其次 `id/asin` 去重，并保留关键字段
更完整的变体记录。

### 2.3 相关性过滤和短名单

`_candidate_shortlist()` 先剔除 `hard_exclusions_en` 命中的记录，再合并两类候选：

1. `strict_relevance()`：核心品类词必须全部出现在标题、摘要或类目中，并排除数字商品；
2. `_broad_relevance()`：至少命中一半查询词，或 Amazon `discoveries.position <= 20`，
   留给后续复核处理近似候选。

每条候选的召回分由 `_candidate_retrieval_score()` 计算：

```text
0.45 * 查询词覆盖率
+ 0.35 * must_have_terms 命中率
+ 0.15 * 搜索位置分 (1 / position)
+ 0.05 * 是否有图片
```

按分数倒序，最多保留 `REVIEW_SHORTLIST_COUNT = 24` 条。中间结果保存为
`ecom_query_audit.json`、`ecom_candidates.json`、`ecom_shortlist.json`。

### 2.4 浏览器兜底

ES 没有复核通过的候选时，Amazon 路由调用 `run_browser_collection()`：搜索最多 2 页，
再将短名单前 `REVIEW_DETAIL_COUNT = 12` 条写入 JSON，调用同一采集器的详情模式补全图片和
公开字段。验证码、机器人页、超时只进入脱敏审计，不绕过访问门槛。相关文件通常为
`browser_search_products.json`、`browser_shortlist.json`、`browser_review_detail_input.json`
和 `browser_*_audit.json`。

## 3. 候选复核和 Top1

`_review_candidates()` 调用 `review_product_candidates()`，最多处理 24 条候选。当前实现的
复核是**本地检索规则**，不是云端 LLM 语义判断：

```python
item["_reference_review_score"] = round(
    float(candidate.get("_retrieval_score") or 0)
    + min(len(normalized.image_urls), 6) * 0.001,
    6,
)
item["_reference_review"] = {
    "recommendation": "retrieval_only",
    "reason": "图片仅作本地分类，未执行语义生成",
}
```

分数按倒序保存到 `<source>_llm_review.json`（文件名沿用历史命名，审计中的
`provider` 是 `local_rules`）。如果候选携带 `_reference_review_score`，直接取复核分最高者；
否则调用 `run_pipeline.rank_products()`，按公开市场信号、文本相关性和可选的主图相似度综合
排序。最终原始记录通过 `_raw_product()` 找回，保证后续仍能访问原始图片 URL 和详情字段。

## 4. Top1 详情图抓取

Top1 已有图片少于 3 张，或详情抓取未成功且图片少于 6 张时，
`collect_top_product()` 写入 `top1_detail_input.json` 并补抓一条 Amazon 详情：

```python
enriched, audit = run_browser_collection(
    output_dir,
    queries,
    products_in=output_dir / "top1_detail_input.json",
    details=1,
    pages=1,
    headed=headed,
)
```

`amazon_browser_collect.enrich_detail()` 从详情页读取主图动态 JSON、缩略图、标题、五点、
价格、评分、评论数、类目、BSR、变体和 `parent_asin`，将最多 12 个图片 URL 放回
`designExtension.design_pictures`，并写入 `detail_status`。若 Top1 仍不足 3 张图片，则从已
复核候选中找第一条图片数不少于 3 张的商品替代，并记录
`_reference_fallback_reason`。

最终写入 `top1.json`，至少包含规范化商品字段、ASIN、`source`、Top1 选择模式和复核审计。

## 5. 下载候选并选择三张参考图

### 5.1 下载、质量检查和去重

`download_reference_candidates()` 通过数据源适配器规范化 URL。Amazon 的
`_amazon_original_image_url()` 移除 `._..._.` 缩略图尺寸修饰，优先请求原图。每次下载：

1. `User-Agent` + `Accept: image/*` 请求，超时 30 秒；
2. Pillow 转 RGB，短边必须不少于 280 px；
3. 计算 8x8 平均哈希，和已接受图片汉明距离 `<= 4` 判为视觉重复；
4. 以 JPEG quality 94 保存，最多接收 `MAX_REFERENCE_CANDIDATES = 12` 张。

下载少于 `REFERENCE_COUNT = 3` 张直接失败。所有成功和失败原因落到
`reference_downloads.json`，图片位于 `reference_candidates/candidate_XX.jpg`。

### 5.2 三图角色选择

`select_generation_references()` 当前委托 `app/vision/local_classifier.py` 的
`select_local_references()`，按本地信号分类：文件名中的尺寸/细节/包装词、白底亮度、边缘
比例等。角色优先级为 `main -> spec_2_image -> detail -> other`，优先选不同角色，直到凑齐三张。

```python
indices = select_local_references(candidates, count=3)  # 返回 1-based 序号
selected = [candidates[index - 1] for index in indices]
```

这一步当前也不是云端 LLM 角色理解；工作流为兼容旧字段会将成功结果的
`selection_mode` 改写为 `llm_role_coverage`，但返回的 `provider` 仍是 `local_rules`。若分类
异常，使用 `_select_diverse_reference_indices()`：先取分辨率最大的一张，再贪心选择与已选图
平均哈希差异最大的图片。最终审计保存为 `reference_selection.json`。

## 6. 复用时的最小接口

复用这段逻辑时只需保证以下契约：

- 输入：一张本地图片、`config`、Amazon ES 地址和可写 `output_dir`；
- 采集记录至少提供 `id/asin`、`title`、`summary`、`categories`、
  `designExtension.design_pictures`、`url`、`discoveries`；
- 自定义数据源实现 `ProductSourceAdapter.normalize_image_url()`、搜索和详情接口，之后仍可
  复用 `_candidate_shortlist()`、`download_reference_candidates()` 和本地三图选择；
- 保留 JSON 审计文件，避免只返回 Top1 而丢失召回、过滤、下载失败和降级原因；
- 生成阶段应把原输入图放在第一张参考图，三张 Top1 参考图随后传入生图 API：
  `references = [input_image, *selected]`。

CLI 入口示例：

```powershell
.\run_single_image.bat --input "D:\path\product.jpg" --skip-images
```

结果根目录为 `output/single-image/run-时间/`。网页 worker 在
`stage_snapshot` 中持久化 `description`、`source`、`top1`、`selection` 和
`selected_reference_paths`，因此阶段失败后可重试而不必重复识图和召回。
