# 本机 Amazon US 采集与 MCP 接入计划

## 1. 当前实测结论

- 2026-09-14 从当前本机直接访问 Amazon.com 搜索页成功，HTTP 200、无 CAPTCHA，并从 `star wand pretend play` 搜索页解析到 48 个商品结果。
- 抽样结果包含真实的 Princess/Star Wand ASIN，证明当前网络环境可以做候选发现。
- 商品详情页返回 HTTP 200，可读取标题和图片，但五点在静态 DOM 中不稳定，因此完整详情应使用 Playwright 浏览器上下文并保留多套解析规则。
- Computer Use/MCP 浏览器插件当前因 Codex 使用 API Key 鉴权而返回 `unsupported Codex auth method: apikey`，本轮无法用该插件直接操作浏览器。这不影响独立运行的 Playwright 本机采集器。

## 2. 数据源可替换架构

统一定义一个数据源接口，后续流程只接收标准商品结构：

```text
ProductSource.fetch_candidates(seed, queries) -> list[RawProduct]
ProductSource.fetch_detail(asin) -> RawProductDetail

BrowserAmazonSource      首期使用本机 Playwright 抓取
ElasticsearchSource     后续读取同事 ecom_amazon 索引
FileSource              支持 JSONL/CSV/XLSX 离线导入和回放
                 |
                 v
ProductNormalizer -> 相似度 -> Top 10 -> GPT -> 生图 -> 审核 Excel
```

切换方式只改配置，例如 `PRODUCT_SOURCE=browser` 改为 `PRODUCT_SOURCE=elasticsearch`。三种来源都必须映射到同一 Pydantic 数据模型，排名和导出模块不感知数据来源。

## 3. 本机浏览器采集范围

### 搜索发现

- 从种子 TXT 提取英文标题并扩展 5 至 10 个搜索词。
- 每个词采集 Amazon US 前 3 至 5 页。
- 提取 ASIN、标题、商品 URL、主图、价格、评分、评论数、广告标记和自然排名。
- 按 ASIN 去重并保留发现来源、搜索词、页码和位置。

### 商品详情

- 对相关性排序后的前 50 至 100 个 ASIN 打开详情页。
- 提取标题、五点、普通详情、A+ 可见文本、品牌、类目、价格、评分、评论数、bought、图片、变体和商品属性。
- 保存原始 HTML 或解析快照用于回归，但设置合理保留期限。
- CAPTCHA、访问拒绝或结构异常时停止当前任务并记录，不自动绕过。

### 图片与排名

- 下载主图用于内部向量计算，不把竞品图片上传 OSS。
- MVP 可使用现有轻量视觉向量；有效验收应换 OpenCLIP/SigLIP。
- 先做商品类型硬过滤，再按可用的 bought、评论、评分、搜索位置和相似度生成低置信度 Top 10。
- 没有 BSR、销量历史时明确标记低置信度，不让 GPT 补造指标。

## 4. 主要代码模块与函数

```text
sources/base.py
  ProductSource.fetch_candidates()  定义统一候选数据接口
  ProductSource.fetch_detail()      定义统一详情数据接口

sources/amazon_browser.py
  build_browser()                   启动持久化 Playwright 浏览器上下文
  search_products()                 采集搜索结果页并处理翻页
  parse_search_page()               将搜索卡片解析为候选商品
  fetch_product_detail()            获取单个 ASIN 详情
  parse_product_page()              解析 Listing、五点、图片和商品属性

sources/elasticsearch.py
  fetch_candidates()                查询同事索引
  fetch_product_detail()            按 ASIN 读取最新文档

normalization/product.py
  normalize_product()               将不同来源映射到统一模型
  validate_product()                检查必填项、数值和 URL

workflows/run_pipeline.py
  run_discovery()                   编排发现、详情、去重和快照保存
  run_full_pipeline()               串联排名、GPT、生图和 Excel
```

## 5. 本机采集运行时间估算

单个种子的推荐规模：5 至 10 个查询、每词 3 页、候选去重后 100 至 300 个、详情抓取 50 至 100 个。

| 环节 | 正常耗时 |
| --- | ---: |
| 搜索页发现 | 3 至 10 分钟 |
| 详情页采集 | 15 至 60 分钟 |
| 图片下载与向量 | 5 至 20 分钟 |
| 排名与 Excel | 1 至 3 分钟 |
| GPT 文案与 4 张生图 | 10 至 30 分钟 |
| 单种子完整流程 | 约 35 至 120 分钟 |

出现慢加载、重试、页面结构变化或 CAPTCHA 时会更久。浏览器任务默认低并发并带随机间隔，速度不是第一优先级。

## 6. 开发计划

### 第 1 天：搜索采集 MVP

- 增加统一 ProductSource 接口。
- 实现 Playwright 浏览器启动、Amazon US 搜索、翻页、ASIN 去重和 JSONL 保存。
- 验收：当前种子能稳定拿到至少 30 个真实 wand 候选。

### 第 2 天：详情解析

- 提取标题、五点、描述、图片、价格、评分、评论数、bought、属性和变体。
- 增加页面 fixture 与字段完整率报告。
- 验收：抽样 20 个商品，核心字段完整率达到约定值。

### 第 3 天：接入现有自动化

- 将 browser/file/elasticsearch 三种来源归一化。
- 接入图片相似度、低置信度 Top 10、GPT 和 Excel。
- 验收：切换配置即可更换数据源，输出结构一致。

### 第 4 至 5 天：稳定性

- 加入断点续跑、缓存、失败队列、限速、超时和解析回归测试。
- 增加 CAPTCHA/访问拒绝检测，不实现绕过。
- 验收：中途中断后可继续，单个商品失败不阻断整批任务。

可运行的本机 MVP 预计 3 个工作日；达到可重复使用、具备基本容错的版本预计 5 个工作日。长期无人值守仍需要持续维护 Amazon 页面解析规则。

## 7. MCP 方案

MCP 是把浏览器或采集器暴露为标准工具协议，本身不负责绕过 Amazon 风控。推荐两种层级：

### 通用 Playwright MCP

Agent 调用浏览器工具执行：打开搜索 URL、读取可访问 DOM、翻页、打开详情、提取字段。适合调试、少量采集和页面变化排查，不适合几百个 ASIN 的高吞吐批量任务。

### 专用 Amazon Crawler MCP（推荐）

在本机 Playwright 采集器外包一层 MCP Server，对外只暴露结构化工具：

```text
amazon_search(query, pages, marketplace="US")
amazon_get_product(asin)
amazon_collect_seed(seed_title, max_candidates)
amazon_get_run(run_id)
amazon_export(run_id, format="jsonl")
```

MCP Server 内部负责浏览器会话、缓存、限速、解析和断点续跑；Agent 只得到结构化 JSON。这样比让 Agent 逐个点击页面更稳定，也便于未来由本机切到服务器。

当前 Computer Use 浏览器插件受 `apikey` 鉴权方式限制，不能作为本轮批量采集执行器。可选路径是安装/配置兼容当前 Codex 鉴权的 Playwright MCP，或者直接运行本项目内的 Playwright 采集器，再逐步封装成专用 MCP Server。

## 8. 合规与运行边界

- 不使用个人买家账户登录采集，不读取购买历史或个人信息。
- 不自动处理 CAPTCHA，不规避浏览器或站点安全机制。
- 对 Amazon 请求限速、缓存和去重，并确认业务使用符合适用条款。
- 竞品图片仅用于内部相似度计算，不作为自有商品图发布。
