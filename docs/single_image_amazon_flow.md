# 单图生图：Amazon 参考商品链路

本文梳理单图生图中“识图 → 爆品召回 → 候选复核 → Top1 详情图抓取 → 三张参考图选择”这一段，方便在其他入口复用。本文以英文文案路由为例：英文路由对应 Amazon；中文路由会切换到淘宝适配器，但候选过滤、下载和参考图选择接口一致。

## 1. 总体流程

```text
输入商品图
  -> 视觉描述（结构化检索字段）
  -> 生成多个检索词
  -> ES 召回 Amazon 候选
  -> 去重、硬排除、严格/宽松相关过滤
  -> retrieval score 排序，保留最多 24 个
  -> 候选规则复核
  -> 选 Top1
  -> Top1 详情页补抓（必要时）
  -> 下载最多 12 张详情图并清洗
  -> 选择 3 张互补参考图
```

单机入口是 app/single_image_generation/workflow.py:457 的
run_single_image_generation。每次运行在独立目录保存中间结果。

```python
description = describe_single_product_image(input_image, config, language)
raw_top, source, audits = collect_top_product(
    description, input_image, destination,
    es_url=configured_es_url(config), config=config,
    image_text_language=language,
)
candidates = download_reference_candidates(
    raw_top, destination / "reference_candidates", source=route.source,
)
selection = select_generation_references(candidates, config, count=3)
selected = [candidates[index - 1] for index in selection["selected_indices"]]
references = [input_image, *selected]
```

## 2. 识图：单图转检索描述

实现：app/importers/vision.py:628-691 的 describe_single_product_image。

Amazon 英文路由输出：

```text
product_title_en
search_keyword_en
product_description_en
exact_search_queries_en
reference_search_queries_en
must_have_terms_en
hard_exclusions_en
```

提示词要求只使用图片中可见且可确认的信息，不能臆测品牌、材质、尺寸、认证、数量或隐藏功能；精确检索词和必须词必须包含已确认的主体品类；硬排除词只能填写与图片主体明确矛盾的品类。

请求和结果校验的关键代码：

```python
response = http_json(
    f"{base_url.rstrip('/')}/responses",
    payload={
        "model": model,
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "image_url": data_url(path), "detail": "high"},
        ]}],
    },
    api_key=api_key,
    timeout=240,
    retries=0,
)
description = _normalize_description(_json_object(_response_text(response)), route)
```

模型按配置顺序回退；全部模型都被限流时抛出 VisionRateLimited，其他失败会汇总为异常。识图结果主要用于检索和提示词注入，不能直接当成已人工确认的商品事实。

## 3. 爆品召回：Amazon ES + 浏览器回退

### 3.1 生成检索词

workflow.py 的 _description_queries 合并核心关键词、精确检索词、参考检索词和兼容字段 search_queries_en，同时保留连字符原形及空格变体，去重后最多 12 个。

`BT`python
queries = [description[route.search_keyword_field]]
for key in (route.exact_queries_field,
            route.reference_queries_field,
            "search_queries_en"):
    values = description.get(key)
    if isinstance(values, list):
        queries.extend(str(value).strip() for value in values)
`BT`

### 3.2 ES 召回和去重

Amazon 且配置 ES 地址时，每个 query 调用 run_pipeline.py 的 fetch_es_candidates。查询使用 operator=and，标题权重最高：

```json
{
  "size": 250,
  "query": {
    "multi_match": {
      "query": "core phrase",
      "fields": ["title^5", "summary^2", "categories", "product_information"],
      "operator": "and"
    }
  }
}
```

ES 连接失败或超时返回空列表，后续自动进入本机 Amazon Playwright 搜索。dedupe_products 按 parent_asin、id 或 asin 去重，同一商品保留关键字段更完整的记录。

### 3.3 候选过滤和短名单

workflow.py 的 _candidate_shortlist 先做硬排除，再接受以下任一条件：

- strict_relevance：核心品类词全部命中，且不是数字商品；
- _broad_relevance：至少命中一半检索词，或在 Amazon 搜索前 20 位出现。

召回分由 workflow.py 的 _candidate_retrieval_score 计算：

```python
score = (
    0.45 * query_coverage       # 检索词覆盖
    + 0.35 * must_term_coverage  # 必须特征覆盖
    + 0.15 * discovery_score     # 1 / Amazon 搜索位置
    + 0.05 * image_score         # 是否有图
)
```

按分数降序保留最多 REVIEW_SHORTLIST_COUNT = 24 个，落盘：

```text
ecom_query_audit.json
ecom_candidates.json
ecom_shortlist.json
```

如果 Amazon ES 没有通过复核的候选，collect_top_product 会调用
run_browser_collection(..., pages=2, details=0) 搜索 Amazon。浏览器搜索得到短名单后，再对前 12 个候选先做详情补全，再进入复核。

## 4. 候选复核和 Top1

### 4.1 当前复核实现

入口函数是 _review_candidates，实际调用 review_product_candidates。当前实现是本地 retrieval-only 规则，不是云端 LLM 语义判断：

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

ecom_llm_review.json / browser_llm_review.json 是历史文件名，不能据此认为这里已经调用了 LLM。若需要接入真正的视觉复核，替换 review_product_candidates 即可，保持返回记录包含 _reference_review_score。

### 4.2 Top1 选择

正常配置路径有 _reference_review_score，直接按该分取第一名；没有配置时才走 run_pipeline.py:rank_products 的综合排序：

```text
hot_score = 0.35 * 购买量 + 0.25 * log(评论量)
          + 0.25 * BSR 质量 + 0.15 * 评分
final_score = 0.60 * hot_score + 0.30 * 品类精准度
            + 0.10 * 标题 Jaccard 相似度
```

有图片时，最多对高分候选加入首图向量相似度，最终分按 0.85 * 原分 + 0.15 * 图片相似度调整。选中后保留原始记录 raw_top，并写入 top1.json。

## 5. Top1 详情图抓取

当 Top1 图片少于 3 张，或已配置服务且详情抓取未成功、图片少于 6 张时，触发详情补抓：

```python
if len(top.image_urls) < 3 or (
    config is not None
    and raw_top.get("detail_status") != "success"
    and len(top.image_urls) < 6
):
    save_json(output_dir / "top1_detail_input.json", [raw_top])
    enriched, audit = run_browser_collection(
        output_dir, queries,
        products_in=output_dir / "top1_detail_input.json",
        details=1, pages=1, headed=headed,
    )
```

Amazon 详情页读取主图 #landingImage 的原图、动态图片和缩略图，并补充标题、卖点、描述、价格、评分、评论数、类目、BSR、属性和 parentAsin。详情图片写回 designExtension.design_pictures，最多保留 12 个，并设置 detail_status。

如果首选商品补抓后仍不足 3 张，则从已复核候选中找下一名图片数不少于 3 的商品替代，并写入 reference_fallback_reason。

## 6. 下载并选择三张参考图

### 6.1 下载和清洗

download_reference_candidates 的处理顺序：

1. 从 normalize_product(raw_top) 读取详情图 URL；
2. Amazon URL 去掉 ._SIZE_. 缩略图修饰，去重，最多处理 12 个；
3. 用 USER_AGENT 请求图片，Pillow 转 RGB；
4. 短边小于 280 像素丢弃；
5. 用 8x8 average hash 去重，汉明距离小于等于 4 视为视觉重复；
6. 保存为 candidate_XX.jpg，质量 94。

```python
url = adapter.normalize_image_url(url)
with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as response:
    payload = response.read()
with Image.open(BytesIO(payload)) as source:
    image = source.convert("RGB")
    if min(image.size) < 280:
        raise ValueError("图片尺寸过小")
    signature = _average_hash(image)
    image.save(target, format="JPEG", quality=94)
```

下载明细写入 reference_downloads.json；有效图片少于 3 张直接失败，不继续生成。

### 6.2 选择三张互补图

当前 select_generation_references 实际调用本地 select_local_references，不是云端 LLM：

```python
priority = {"main": 0, "spec_2_image": 1, "detail": 2, "other": 3}
classified = [(i, classify_image(path)) for i, path in enumerate(paths, 1)]
classified.sort(key=lambda item: priority.get(item[1]["role"], 9))
```

分类依据包括文件名、尺寸词、亮度和边缘比例。选择时优先覆盖不同角色（主图、规格图、详情图），返回 1-based 下标。入口随后把下标转为本地绝对路径，并写 reference_selection.json。

如果本地分类异常，降级到 _select_diverse_reference_indices：先选像素面积最大的图片，再反复选择与已选图片 average hash 距离最大的图片，直到凑齐 3 张。

最终给生图模块的参考图固定为：

`BT`python
references = [input_image, reference_1, reference_2, reference_3]
`BT`
。
