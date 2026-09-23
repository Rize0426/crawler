# Top1 与参考图共享优化计划看板

> 范围：单图/批次的候选召回、Top1 选择、详情补抓、参考图下载与审计。
> 不修改 `resources/image_prompt_template.txt` 或 `resources/image_prompt_template_Chinese.txt` 的中文提示词主体。
> 本阶段只完成定向勘察和计划，不修改业务代码。

## 状态

- [x] 限定到相关目录并完成文件级调用链勘察
- [x] 确认批次当前只复用参考图下载/筛选，不复用单图候选召回和 Top1 规则
- [x] 确认当前轻量图片向量可以用于输入图与候选参考图相似度比较
- [x] 记录不引入 CLIP/SigLIP 的决策
- [x] 确认相似度应基于输入图与候选商品抓取图逐图比较，而非只比较商品首图
- [x] 形成分阶段改造计划和验收条件
- [ ] 抽取数据源无关的候选召回与 Top1 选择公共层
- [ ] 统一轻量图片特征、候选多图聚合和缺失数据降级规则
- [ ] 接入单图和批次入口并保持任务快照/恢复行为
- [ ] 完成两阶段复核、审计产物和回归测试

## 已核实的现状与文件定位

### 单图入口与现有增强逻辑

- `app/single_image_generation/service.py:90`：单图任务阶段编排；在 `:115` 调用 `collect_top_product`，在 `:123` 调用 `download_reference_candidates`。
- `app/single_image_generation/workflow.py:119`：把视觉描述中的查询字段合并成检索词。
- `app/single_image_generation/workflow.py:219`：当前单图有严格候选与宽松候选合并的短名单逻辑。
- `app/single_image_generation/workflow.py:240`：当前候选复核实际是本地检索分数排序，不是真正的两阶段 LLM 证据复核。
- `app/single_image_generation/workflow.py:259`：单图数据源搜索、详情补抓、候选轮换和 Top1 选择集中在此文件。
- `app/single_image_generation/workflow.py:412`：详情图下载、尺寸/网络/重复过滤及候选切换。
- `app/single_image_generation/workflow.py:469-511`：实际下载筛选只做图片尺寸、网络和感知哈希去重；尚未比较输入图与抓取参考图的轻量向量。
- `app/single_image_generation/workflow.py:530`：本地参考图角色/差异选择的降级逻辑。

### 批次入口与当前分叉

- `run_pipeline.py:102`：批次搜索词由标题和搜索词建议生成；当前会添加 `best seller` 变体。
- `run_pipeline.py:135`：`strict_relevance` 要求所有核心词命中，且没有统一应用宽松候选策略。
- `run_pipeline.py:280`：`rank_products` 仍按热度 60%、品类 30%、标题 10% 的旧权重排名。
- `run_pipeline.py:478-564`：批次只保存严格相关候选，严格候选为空时不能保留近似参考商品；ES、Amazon 浏览器和淘宝路径各自重复过滤。
- `run_pipeline.py:566-580`：批次 `top10.json` 来自旧 `rank_products`，不是单图的候选复核/素材可用性结果。
- `run_pipeline.py:598-609`：批次通过公共入口补齐参考图，但输入候选已经被旧召回和旧排名限制。
- `app/vision/reference_service.py:20`：目前真正共享的只有参考图下载和本地图片选择，且反向导入单图 workflow。
- `app/pipeline/context.py:113`：批次商品快照和 `seed_images`/`reference_images` 的输入边界。

### 视觉、特征与数据源边界

- `app/importers/vision.py:515`：单图视觉描述提示和当前描述字段契约。
- `app/importers/vision.py:647`：单图图生文入口；需要扩展为多类别假设/特征层级，但不涉及生图模板。
- `app/importers/vision.py:713`：`review_product_candidates` 当前仅按检索分数排序，需改为两阶段证据复核接口。
- `app/product_utils.py:88`：现有轻量 `image_vector`（RGB 布局 + 颜色直方图）。
- `run_pipeline.py:214`：另一套 `robust_image_feature`（颜色布局 + 边缘 + 直方图）；两套实现特征不同，不能直接混算，应选定一个带版本的公共实现。
- `run_pipeline.py:251`、`:322`：批次输入图与候选主图的轻量视觉相似度计算位置。
- `run_pipeline.py:320-331`：当前只比较种子图均值与每个候选首张图；新公共服务应改为逐图配对比较并显式验证特征维度。
- `app/single_image_generation/workflow.py:342-353`：存在 `_reference_review_score` 时直接按该分数选 Top1，会绕过旧视觉排名。
- `app/single_image_generation/workflow.py:519-546`：aHash 只用于抓取图之间的重复检测/多样性，不代表输入图与候选图相似度。
- `app/pipeline/stages.py:145-174`、`:243-249`：Web/worker 批次阶段另有 strict-only 候选收集；公共召回接入时需和 CLI 一起覆盖。
- `app/pipeline/stages.py:268-292`、`:356-376`：Web 阶段执行旧批次排名并调用共享参考图服务；当前参考图服务未接收输入主图用于候选视觉比较。
- `app/product_sources/contracts.py`、`app/product_sources/amazon.py`、`app/product_sources/taobao.py`：数据源统一适配器；查询级审计应在此契约之上归一化。

## 目标架构

### 1. 统一检索意图，不耦合输入方式

新增一个数据源无关的检索意图结构（建议放入 `app/vision/candidate_retrieval.py`，中文注释说明字段分类）：

- `category_hypotheses`：2-3 个商品类别假设。
- `must_have_terms`、`optional_terms`、`hard_exclusions`：必须、可选、硬排除分离。
- `approximate_reference_categories`：允许作为构图、细节和品牌故事参考的近似类别。
- `core_queries`、`synonym_queries`、`scenario_queries`：核心词、同义词、使用场景三层查询。

单图由 `describe_single_product_image` 转换；批次由标题、搜索词建议和已有商品事实转换。两条流程只在“如何得到检索意图”上不同，后续候选处理完全共用。

### 2. 候选召回与审计公共层

建议新增 `app/vision/candidate_retrieval.py`（或同职责的现有模块，实施时避免重复抽象），负责：

- 对所有查询执行严格候选与宽松候选的并集，不再使用 `strict or broad` 导致一侧丢失的分支结构。
- 硬排除词在所有分支、所有数据源和详情补抓结果上统一生效。
- 移除每个查询自动追加的 `best seller` 变体；保留商品热度作为最后排序信号。
- 对每个查询记录 `source/query/level/started_at/finished_at/count/error/status`，区分“正常零结果”和“查询失败/门禁”。
- 统一 parent ASIN/商品 ID 去重，保留字段更完整且发现来源更丰富的记录。
- 在第一阶段保留约 20-30 个候选，在第二阶段详情补抓后保留约 10-15 个复核候选。

### 3. 轻量图片向量比较方式

可以直接比较抓到的参考图向量，但只能作为视觉近似信号：

1. 输入图与候选主图/详情图使用相同预处理：EXIF 方向、RGB、固定尺寸缩放和特征版本。
2. 统一现有 `robust_image_feature`/`image_vector` 的实现并显式校验维度；不引入语义模型。
3. 对“每张候选商品图 x 每张输入主图”逐图计算颜色、布局、边缘分量相似度。商品匹配分取候选图分数中的最高值与 Top 2-3 均值组合，并记录 max、top-k mean、有效图数；细节图角色多样，不能要求每张图都像输入主图。
4. 批次多张输入主图逐张匹配后稳健聚合，不先求一个均值向量以免稀释不同视角/颜色；单图使用其单张输入图。
5. 视觉分数不单独淘汰候选。先通过最低文字/类别相关性，再用视觉分数排序；候选不足时降级并记录原因。Cosine 不是概率，背景/角度/裁剪会影响分数，现阶段不设置硬阈值。
6. 审计保存每对输入图与候选图的分量分数、原始 cosine、聚合方式、特征版本、有效图片数和失败图片数；向量失败记 `null + reason`，不记成 0 分。

建议的首轮权重假设：品类一致度 35%、轻量视觉相似度 20%、参考图丰富度 20%、热度 15%、LLM 外形/参考价值 10%。用户原提议的视觉 30% 可作为校准目标；由于轻量向量不是语义向量，实施后应以带标注运行样本验证是否适合提高到 30%，不将任一权重视为未经验证的固定结论。

### 4. 两阶段复核

- 第一阶段：用标题、摘要、类目和缩略图对 20-30 个候选打分，输出品类一致度、外形相似度、参考价值、素材丰富度、排除原因和证据摘要。
- 第二阶段：对前 10-15 个候选抓详情页和多张图片，再次复核；输入包含 Bullet、描述、类目、详情图片列表和本地视觉分数。
- 不再使用单一布尔“同类/非同类”。没有完全同类时，保留最接近的 3 个候选及差距，允许参考价值最高的近似商品继续生成。
- LLM 超时、限流或 JSON 失败时，使用本地文字 + 轻量视觉 + 素材完整度降级，不清空候选。

### 5. Top1 与参考图选择

- 先应用硬排除和最低相关性门槛，再比较综合分；热门异类不能因热度高直接胜出。
- 热度字段缺失表示“未知”，不能与真实零值混淆；当前 `percentile_ranks` 已让相同值共享平均名次，需修正的是 `normalize_product` 把缺失字段归为 0 的缺失值语义。
- Top1 必须在实际下载、尺寸校验、HTTP 校验和重复过滤后至少得到 3 张可用详情图。
- 当前候选不足时按候选池轮换；若严格同类全部失败，选择参考价值最高的近似候选，并在 `top1.json`/报告中记录 `fallback_reason`。
- 把下载器和本地参考图选择从单图 workflow 中抽到公共参考图层，避免 `app/vision/reference_service.py` 反向依赖单图目录。

### 6. 运行产物与恢复

每次单图和批次运行都应保存：

- `input/`：复制本次实际输入原图，避免用户替换源文件后无法复盘。
- `all_candidates.json`、`shortlist.json`、`rejected_candidates.json`。
- `ecom_query_audit.json`/`browser_audits.json`：查询级命中数、耗时、错误、门禁和查询层级。
- `top1.json`、`reference_downloads.json`、`reference_selection.json`。
- 失败时列出最接近的 3 个 Amazon/淘宝链接、各项分数、实际可用图片数和失败原因。
- 单图 `stage_snapshot` 和批次 `PipelineContext` 保留候选池、Top1、降级原因，保证重试不重新猜测输入。

## 分阶段实施顺序

### 阶段 A：契约与特征统一

- [ ] 定义检索意图、候选评分、查询审计和 Top1 选择结果的内部结构。
- [ ] 把轻量特征实现集中到一个模块，保留兼容包装函数；补充特征版本、维度校验和分量分数。
- [ ] 把 URL 规范化和参考图下载从 `single_image_generation/workflow.py` 解耦，修正 Amazon 适配器对单图 workflow 的反向导入。

### 阶段 B：公共召回与复核

- [ ] 实现严格/宽松候选并集、全分支排除词、同义词/场景查询和查询级审计。
- [ ] 实现第一阶段候选排序、详情补抓和第二阶段复核。
- [ ] 实现本地视觉/文本降级与近似参考候选保留。

### 阶段 C：接入两条流程

- [ ] 单图：视觉描述 -> 检索意图 -> 公共召回/Top1 -> 公共参考图服务；保留现有任务状态和可恢复快照。
- [ ] 批次：标题/搜索词建议 -> 同一检索意图 -> 公共召回/Top1；替换 `run_pipeline.py:478-580` 的旧严格过滤和热度优先路径。
- [ ] 批次继续通过公共参考图服务生成 `reference_paths`，但输入改为完整候选池和已验证 Top1，而不是只读旧 `top10.json`。

### 阶段 D：审计、测试与回归

- [ ] 补齐输入原图复制、候选/拒绝/失败报告和恢复快照。
- [ ] 增加严格候选被排除、宽松近似候选、查询失败/正常零结果、详情图不足换候选、LLM 失败降级等夹具。
- [ ] 增加轻量向量同图/相似构图/不同构图、维度不匹配和缺失分数降级测试，以及逐图配对 `max + top-k mean` 聚合测试。
- [ ] 增加批次与单图共享公共服务的调用契约测试，确保两边 Top1/参考图行为一致。
- [ ] 定向运行相关 pytest、模板 SHA-256 校验、`git diff --check`；不做全项目无关重构。

## 验收标准

- 批次和单图使用同一个候选召回、Top1 评分和参考图下载服务，仅输入检索意图的来源不同。
- 严格候选为空但存在近似候选时，不会直接报“未找到商品”；能输出近似 Top1 和明确降级原因。
- 查询失败与正常零结果在审计中可区分；候选详情不足时能按实际可下载图片数切换候选。
- 轻量向量相似度可复现、同维、可审计，但不会绕过文字/品类最低相关性门槛。
- `image_prompt_template` 与 `image_prompt_template_Chinese` 的中文提示词主体哈希不变。
- 现有单图任务取消、限流、重试和批次输入隔离行为不回退。

## 当前暂停门禁

批次输入边界建议使用 `PipelineContext.seed_images` 中的主图；若一件商品有多张输入主图，则逐张比较后稳健聚合。尺寸图、风格参考图和非主体详情图默认不参与相似度基准。此边界仍是建议，实施前需确认是否要把其他输入图角色纳入。
