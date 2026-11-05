# ERP 接入与网页端优化执行规划

## 1. 目标与范围

本计划面向当前 Amazon 商品研究、文案、生图与导出流程，扩展成“企业级后台 + 网页端工作台 + ERP 系统联动”的统一产品能力。目标是把现有命令行/脚本式流程升级为：

1. 网页端提交任务：上传种子图、参考图、业务参数；可视化查看任务状态与结果。
2. ERP 接入：与 ERP 系统对接，支持任务创建、状态同步、结果回写、字段映射和审核状态回传。
3. LLM 识图增强：通过上传的商品图片、参考图片与页面截图，使用视觉大模型提取商品信息、生成搜索词、辅助 Amazon 候选抓取与同类商品识别。
4. 自动化输出：生成 Top 10 候选、Listing 文案、营销图、Excel 导出与 ERP 可消费结果。

适用范围：

- 当前已有的 Amazon 采集、评分、文案、图片生成、Excel 导出能力。
- 新增网页端任务管理、权限、日志、审计、 ERP 同步。
- 通过图片/参考图输入，提升“商品识别 + 亚马逊相似商品抓取 + 报价/属性补齐”的质量。

---

## 2. 当前项目现状评估

当前仓库已经具备以下基础能力：

- 命令行入口：`run_pipeline.py`, `run.bat`
- 结构化模块：`app/` 下已有配置、采集、生成、导出、校验模块
- 输入源：TXT、图片、参考图、商品事实文件
- 输出：候选结果、Listing、图片、Excel、审计报告
- 已有能力：Amazon 数据读取/浏览器采集、图片生成、OSS 上传、Excel 导出

当前升级重点不是重写已有能力，而是把它们封装成：

- Web 任务接口
- 后端任务编排
- ERP 适配层
- LLM 视觉识别层
- 统一结果模型与状态流

---

## 3. 总体架构方案

### 3.1 目标架构

```text
ERP / 用户前端
    |
    v
Web Portal（任务创建、审核、结果查看）
    |
    v
Backend API（任务编排、状态管理、权限控制）
    |
    +--> Business Orchestrator（种子解析 / 采集 / 排名 / 生成 / 导出）
    +--> Vision Service（LLM 识图、搜索词生成、图片相似度分析）
    +--> ERP Adapter（任务下发、状态回传、结果同步）
    +--> Data Store（PostgreSQL / SQLite + 文件存储）
    +--> Queue（Celery/RQ 或内置任务队列）
```

### 3.2 核心组件

#### 3.2.1 Web Portal

- 任务创建页：上传商品图片、参考图、种子标题、业务字段
- 任务列表页：状态、进度、失败原因、结果下载
- 审核页：候选 Top 10、文案草稿、图片结果、ERP 同步状态
- 设置页：模型配置、接口配置、数据源配置、权限管理

#### 3.2.2 Backend API

- 创建/查询/重试任务
- 查询任务状态与输出文件
- 接收 ERP 事件、推送结果
- 处理图片、参考图、附件上传

#### 3.2.3 Vision Service

- 上传图片识别：提取商品名称、颜色、材料、尺寸、产品功能、风格
- 参考图分析：识别主体、版式、布局、主要卖点、信息层级
- 搜索词生成：基于识别结果生成更准确的 Amazon 检索词
- 同类商品召回：结合文本+视觉特征进行候选过滤和排序

#### 3.2.4 ERP Adapter

- 任务同步：将任务信息发送到 ERP
- 结果同步：把 Top 10、文案、图片 URL、导出文件回传 ERP
- 状态回调：任务状态、审核状态、失败原因
- 字段映射：ERP 字段与内部结构化字段映射

---

## 4. 业务流程重构方案

### 4.1 新增端到端流程

```text
ERP 发起任务
   |
   v
Web Portal 接收并校验
   |
   v
任务创建（任务ID, 商品信息, 上传图片, 参考图, 模板）
   |
   v
Vision Service 对图片进行分析并生成商品画像
   |
   v
Amazon Query Planner 生成搜索词并触发采集
   |
   v
候选抓取 / 去重 / 相似度重排 / Top 10
   |
   v
Listing Generator + Image Generator
   |
   v
校验与导出（Excel / JSON / PDF / ERP payload）
   |
   v
状态回传 ERP + 前端展示
```

### 4.2 关键功能点

#### 4.2.1 图片输入与视觉理解

- 支持上传：主图、参考图、卖点图、详情页截图
- 使用 LLM/VLM 提取：
  - 商品名称/主体特征
  - 成分/材质/颜色/尺寸
  - 关键卖点与风格
  - 禁止误用信息（年龄、认证、安全声明等）
- 输出结构化 JSON 给后续采集和生成模块复用

#### 4.2.2 亚马逊抓取增强

- 基于视觉分析结果生成更准确的搜索词
- 根据参考图和主图进行相似度排序
- 对候选商品进行文本、图像、类目三维过滤
- 将现有的 `run_pipeline.py` 逻辑封装成可调用任务步骤

#### 4.2.3 ERP 集成

- 支持 ERP 通过 REST API 创建任务
- 支持按任务 ID 查询状态与结果
- 支持回写：
  - 商品主图 URL
  - Listing 文案
  - Top 10 候选
  - 导出文件地址
  - 审核状态
  - 失败原因

---

## 5. 功能拆分与实施模块

### 模块 A：Web 端工作台

优先级：P0

功能：

- 登录/权限
- 任务列表
- 任务创建
- 图像上传与预览
- 任务状态看板
- 审核与回放
- 下载结果

建议技术栈：

- 前端：React / Next.js / Vue 3（建议 Next.js，便于后续接入后台 API）
- 后端：FastAPI（现有 Python 生态较强，适合直接调用当前 `app/` 模块）
- 数据库：PostgreSQL（生产）/ SQLite（开发）

### 模块 B：任务编排与状态管理

优先级：P0

功能：

- 任务表、任务步骤表、输出表
- 并发控制、重试、超时
- 断点续跑
- 日志与审计

### 模块 C：视觉理解服务

优先级：P0

功能：

- 图片 OCR / 商品识别
- 参考图结构分析
- 搜索词自动扩展
- 同类商品相似度摘要

建议接口：

```json
POST /vision/analyze
{
  "images": ["file1", "file2"],
  "task_type": "seed_product_analysis",
  "context": {
    "title": "Star Wand",
    "market": "Amazon US"
  }
}
```

返回：

```json
{
  "product_profile": {
    "core_product": "star wand",
    "color": ["blue", "purple"],
    "material": ["3D printed plastic"],
    "style": ["kids pretend play", "party prop"],
    "constraints": ["no claimed safety certification"]
  },
  "search_terms": [
    "star wand toy",
    "3d printed magic wand",
    "princess wand party favor"
  ],
  "image_summary": []
}
```

### 模块 D：ERP 适配层

优先级：P1

功能：

- ERP 任务拉取 / 下发
- ERP 结果同步
- 状态回调
- 任务状态 webhook

建议接口：

```json
POST /erp/tasks
{
  "erp_task_id": "ERP-1001",
  "product_name": "Star Wand",
  "seed_images": [],
  "reference_images": [],
  "business_fields": {
    "brand_id": "",
    "category_id": "",
    "price": 19.99
  }
}
```

### 模块 E：结果导出与审核

优先级：P1

功能：

- 导出 Top 10、文案、图 URL、审核报告
- 可下载 Excel / JSON / CSV
- 提供人工审核界面
- 支持“通过/退回/补充信息”状态

---

## 6. 数据模型设计建议

### 6.1 任务模型

```text
Task
- id
- erp_task_id
- status
- source
- created_at
- updated_at
- business_fields
- seed_title
- upload_files
- reference_files
- result_files
- error_message
```

### 6.2 任务步骤模型

```text
TaskStep
- id
- task_id
- step_name
- status
- started_at
- finished_at
- input_summary
- output_summary
- error_message
```

### 6.3 Result 模型

```text
Result
- id
- task_id
- result_type (top10, listing, image, excel, report)
- file_path
- public_url
- metadata
```

### 6.4 ERP 同步模型

```text
ERPEvent
- id
- task_id
- event_type
- payload
- created_at
- delivered_at
```

---

## 7. 与现有项目的落地映射

### 7.1 可直接复用的文件/模块

- `run_pipeline.py`：保留为后端核心任务执行器
- `app/`：继续作为业务核心代码，新增 `api/`、`web/`、`erp/`、`vision/` 子模块
- `resources/`：配套图片、样例、模板、映射文件
- `tests/`：新增 API、Web、ERP、Vision 的回归测试

### 7.2 建议新增目录

```text
app/
  api/
    routes.py
    schemas.py
  web/
    portal.py
  erp/
    adapter.py
    schemas.py
  vision/
    service.py
    prompts.py
  tasks/
    orchestrator.py
    manager.py
  storage/
    file_store.py
```

### 7.3 迁移策略

- 第 1 阶段：不动现有 `run_pipeline.py` 逻辑，先把它封装为任务 API
- 第 2 阶段：前端只调用 API，不直接访问脚本
- 第 3 阶段：把脚本重构为异步任务，前端展示状态和输出

---

## 8. 执行阶段规划

### 阶段 0：需求澄清与接口协议冻结（3~5 天）

交付物：

- ERP 侧字段清单
- Web 端所需页面清单
- 图片上传规范
- 任务状态字段定义
- 权限与角色定义

关键输出：

- `ERP-Task-Contract.md`
- `Task-State-Diagram.md`
- `Image-Upload-Spec.md`

### 阶段 1：Web 后台 + 任务管理（5~7 天）

交付物：

- Web 任务创建页
- 任务列表页
- 任务详情页
- 后端 API（创建、列表、状态、结果）
- 文件上传与下载

验收：

- 能通过网页提交一个新任务
- 能看见任务状态变化
- 能下载结果文件

### 阶段 2：LLM 识图与 Amazon 抓取增强（7~10 天）

交付物：

- 图片分析接口
- 从图片提取商品画像
- 基于视觉分析生成搜索词
- 结合图像相似度进行候选排序

验收：

- 上传一张商品图后，系统能输出结构化商品画像
- 生成的搜索词覆盖主流同类商品
- Top 10 候选质量明显优于纯文本检索

### 阶段 3：ERP 对接（5~7 天）

交付物：

- ERP 任务同步接口
- ERP 结果回写接口
- 任务状态回调
- 失败/成功事件同步

验收：

- ERP 可创建任务
- ERP 可收到处理结果与状态更新
- 结果可落库并展示在 Web 端

### 阶段 4：审核与生产化（5~7 天）

交付物：

- 人工审核页
- 日志、审计、重跑、回放
- 监控指标
- 权限与密钥管理
- Docker / 部署脚本

验收：

- 任务可恢复、可重试、可追踪
- 运行日志中不泄漏密钥
- 可在生产环境稳定运行

---

## 9. 关键接口设计

### 9.1 任务创建接口

```http
POST /api/tasks
```

请求：

```json
{
  "erp_task_id": "ERP-1001",
  "seed_title": "Star Wand",
  "business_fields": {
    "brand_id": "",
    "category_id": "",
    "price": 19.99
  },
  "upload_files": ["main.jpg"],
  "reference_files": ["ref1.jpg", "ref2.jpg"],
  "market": "Amazon US"
}
```

响应：

```json
{
  "task_id": "task_001",
  "status": "queued"
}
```

### 9.2 任务状态接口

```http
GET /api/tasks/{task_id}
```

返回：

```json
{
  "task_id": "task_001",
  "status": "running",
  "steps": [
    {"name": "vision_analysis", "status": "done"},
    {"name": "amazon_discovery", "status": "running"}
  ]
}
```

### 9.3 ERP 回调接口

```http
POST /erp/callback
```

内容：

- 任务状态
- 结果 URL
- 失败原因
- 审核状态

---

## 10. 技术实现建议

### 10.1 后端推荐

- Python + FastAPI：最适合现有仓库生态
- worker：Celery / RQ（或直接在线程池 + 多进程）
- 数据库存储：PostgreSQL
- 文件存储：本地文件系统 / OSS

### 10.2 前端推荐

- Next.js + TypeScript
- 页面：任务列表、任务详情、审核页、设置页
- 组件：上传区、图片预览、结果卡片、状态流转

### 10.3 LLM 识图推荐方式

- 使用支持图像输入的多模态模型（如 GPT-4o / GPT-4.1 系列或同类模型）
- 对输入图进行统一预处理：
  - 裁剪主体
  - 去除水印
  - 提取标题/主体/颜色/材质
- 识别结果先输出结构化 JSON，再由后续流程使用

### 10.4 采集增强建议

- 把“纯文本检索词扩展”升级为“文本 + 图像 + 特征摘要”联合召回
- 对亚马逊候选商品做图片相似度，对比参考图与主图
- 让生成模块只消费已确认的事实字段，避免幻觉

---

## 11. 质量与合规要求

### 11.1 数据合规

- 不要把未经确认的材质、尺寸、年龄、认证、配件写入结果
- 参考图仅用于版式和风格，不可直接当作真实销售事实
- 对 Amazon 页面抓取要遵循平台条款、robots 和抓取限制

### 11.2 安全要求

- 任何图片、文本、URL 结果都要做审计
- 存储的图片与结果文件支持回溯
- 密钥、Token、Cookie 必须在后端安全存储
- 日志不得包含完整授权头

### 11.3 质量门禁

- Top 10 必须有可解释原因
- 图片/文案生成失败时要保留中间结果
- ERP 同步失败要有重试和补偿机制

---

## 12. 里程碑与验收标准

### 里程碑 1：Web + 任务系统

验收标准：

- 可在网页端创建、查询、下载任务
- 可查看任务进度和失败原因

### 里程碑 2：LLM 识图增强

验收标准：

- 上传图片后能得到结构化商品画像
- 搜索词生成更准确
- Top 10 候选覆盖质量提升

### 里程碑 3：ERP 接入

验收标准：

- ERP 可以创建任务并收到处理结果
- 结果与状态可在 ERP 内消费

### 里程碑 4：生产化

验收标准：

- 可稳定跑通整套流程
- 可断点重跑
- 可审计、可回溯、可监控

---

## 13. 风险与规避

### 风险 1：图片识别结果不稳定

规避：

- 使用结构化 JSON 输出
- 做事实校验和禁止词规则
- 对不确定项保留人工审核

### 风险 2：Amazon 抓取受限

规避：

- 优先使用已授权数据源
- 对抓取失败做退避与回放
- 只在必要时启用浏览器采集

### 风险 3：ERP 字段不一致

规避：

- 先做字段映射表
- 结果以 JSON 形式交付 ERP
- 保留内部字段和 ERP 字段双套模型

### 风险 4：Web 端和后台职责混淆

规避：

- Web 端只负责交互与展示
- 业务逻辑全部集中在后台服务

---

## 14. 推荐的第一版实施顺序

建议按下面顺序推进，风险最小：

1. 先做 Web 任务创建 + 任务列表 + 状态查看
2. 再接入图片上传 + LLM 识图服务
3. 再把识图结果接入现有 Amazon 抓取与生成流程
4. 再做 ERP 任务同步和结果回写
5. 最后做审核页、监控与部署

这样可以最快形成“可用闭环”，而不是一开始就做全功能。 

---

## 15. 建议的下一步动作

1. 确认 ERP 侧具体字段、鉴权方式、回调地址和同步频率。
2. 确认 Web 端的角色权限：管理员、运营、审核、财务等。
3. 确认图片识别模型和接口：是直接调用现有多模态模型，还是新增统一视觉服务。
4. 确认 Excel 导出模板与 ERP 所需字段对应关系。
5. 制定“第一版最小可用范围”：仅支持主图+参考图上传、Top 10 候选、Listing、图片和 ERP 同步。

---

## 16. 一句话总结

当前项目的最合理升级方向不是简单把脚本改成网页，而是把现有的采集、识图、生成、导出能力做成一个“可编排的任务系统”，再通过 Web 端负责交互、通过 ERP 适配层负责企业协同、通过 LLM 视觉能力提升 Amazon 抓取的准确性和效率。
