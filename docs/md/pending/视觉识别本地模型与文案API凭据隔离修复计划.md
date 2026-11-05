# 视觉识别本地模型与文案 API 凭据隔离修复计划

## 1. 状态与边界

- 状态：待执行，本文档只完成调查和计划，不修改业务代码。
- 执行方式：后续只使用当前单一智能体，不再启动多智能体。
- 范围：仅修复商品图片的视觉识别链路、配置隔离、失败状态和测试。
- 非范围：不改动 `resources/image_prompt_template.txt` 的中文提示词主体，不修改文案生成 API 的业务逻辑，不调整 Dramatiq 工作队列并发度。
- 说明：用户所说的“停止多线程处理”指停止多智能体，不代表要把应用任务队列改为单工作线程。

## 2. 已确认的当前问题

1. `app/importers/vision.py::_vision_routes` 使用 `AIHUB_BASE_URL`、`AIHUB_API_KEY` 和 `AIHUB_TEXT_MODEL` 组装视觉路由。
2. 备用视觉路由还会读取 `AIHUB_TEXT_FALLBACK_*`，并可回退到 `AIHUB_IMAGE_*` 凭据，没有独立的本地识图配置边界。
3. `analyze_product_images` 使用文案 API 配置判断视觉服务是否可用。
4. `describe_single_product_image` 的缓存键使用 `AIHUB_TEXT_MODEL`，更换本地模型后容易污染或误用旧缓存。
5. `tests/test_single_image_generation.py` 使用文案 API key 模拟视觉请求，错误的配置契约已被测试固化。
6. `analyze_product_images` 捕获大部分异常后返回 `available: false`，`parse_import` 仍可把导入记录写为 `completed`，导致“识图失败但解析完成”。
7. 仓库内未找到 Ollama、vLLM、LocalAI、LM Studio 或其他本地 VLM 的现成运行配置。
8. 已有待执行文档记录本机为 NVIDIA GeForce 920M，不满足现代视觉模型的正式 GPU 推理要求。

## 3. 目标架构

```text
图片导入/单图任务
  -> 视觉识别服务接口
  -> 本地 VLM 适配器
  -> 本地 OpenAI 兼容或原生推理端点
  -> 严格 JSON 解析与 Schema 校验
  -> 可审计结果/明确失败状态
```

视觉链路不得读取以下文案生成配置：

- `AIHUB_BASE_URL`
- `AIHUB_API_KEY`
- `AIHUB_TEXT_MODEL`
- `AIHUB_TEXT_FALLBACK_*`

生图链路现有 `AIHUB_IMAGE_*` 配置不在本次修复范围内，也不允许被本地识图链路借用。

## 4. 本地模型配置契约

拟新增独立配置，最终名称在实施前确认：

```dotenv
LOCAL_VISION_PROVIDER=openai_compatible
LOCAL_VISION_BASE_URL=http://127.0.0.1:<port>/v1
LOCAL_VISION_MODEL=<local-multimodal-model>
LOCAL_VISION_TIMEOUT_SECONDS=180
```

- 默认不配置 API key，也不允许从 `AIHUB_API_KEY` 回退。
- `LOCAL_VISION_BASE_URL` 必须是回环地址或明确批准的局域网地址；远程公网 URL 应在启动预检阶段被拒绝。
- 本地服务未启动、模型不存在或不支持图片时，必须显式失败，不回退到文案 API。
- 缓存键必须包含本地 provider、模型、Schema 版本和提示词版本。

## 5. 分阶段修复计划

### 阶段 0：确认本地运行时和模型

1. 确认“本地”是当前 Windows 主机还是已批准的局域网 GPU 主机。
2. 确认运行时：Ollama、LM Studio、LocalAI、vLLM 或其他服务。
3. 确认支持图片输入的具体模型和版本。
4. 在本机 920M 环境上执行内存、首次加载时间、单图耗时和 JSON 合规率基准测试。

验收：一张正常商品图能在不读取任何 AIHUB 凭据的情况下返回有效 JSON。

### 阶段 1：拆分视觉配置和客户端

1. 在 `app/vision/` 下新增本地视觉客户端模块，使用中文模块说明和函数注释。
2. 客户端只接收 `LOCAL_VISION_*` 配置，不接收通用配置字典中的 AIHUB key。
3. 将本地端点、超时、模型能力校验和请求构建收口到该模块。
4. 新增启动预检，验证端点为本地/局域网、模型存在并且支持多模态输入。

验收：代码搜索能证明本地视觉客户端没有引用 `AIHUB_*`。

### 阶段 2：切换全部识图入口

1. 修改 `app/importers/vision.py::_vision_routes` 和 `_chat_vision`，或用单一本地路由构建器替换它们。
2. 切换 `analyze_product_images`、`describe_single_product_image`、`review_product_candidates` 和 `select_generation_references`。
3. 保留现有图片缩放、Base64 编码和 JSON 输出契约，仅替换模型路由层。
4. 将缓存键从 `AIHUB_TEXT_MODEL` 切换到本地模型标识。

验收：上述四个入口断网也不会尝试访问 AIHUB 或其他公网模型端点。

### 阶段 3：修正失败和零字段状态

1. 新增有类型的本地视觉异常：未配置、服务不可达、模型不兼容、JSON 无效和超时。
2. 导入任务在视觉失败且未获得任何有效字段时，不得标记为 `completed`。
3. 对已由 TXT/JSON 获得字段但视觉失败的记录，标记为部分成功并要求人工确认。
4. 日志只记录本地 provider、模型、错误类型、耗时和脱敏请求 ID，不记录图片 Base64 或凭据。

验收：视觉服务停止时界面显示“本地视觉服务不可用”，不再显示“解析完成，已填入 0 个字段”。

### 阶段 4：测试与防回归

1. 将视觉测试的配置替换为 `LOCAL_VISION_*`。
2. 新增测试：即使存在 `AIHUB_API_KEY`，视觉请求也不会读取或发送它。
3. 新增测试：本地视觉未配置时禁止回退到公网路由。
4. 新增测试：正常图、模糊图、非商品图、错误 JSON、超时、模型不支持图片、缓存命中和模型切换。
5. 保留 `test_image_prompt_template_hash_is_fixed`，确认中文提示词主体未变化。

验收：相关单元测试、导入集成测试和静态凭据隔离检查全部通过。

### 阶段 5：灰度与上线

1. 先在本地用固定样本集跑准确率、JSON 合规率、P50/P95 耗时和内存峰值。
2. 用少量失败导入记录手动重试，不重复处理已成功文件。
3. 确认稳定后再开放新导入，保留人工录入降级路径。
4. 回滚时只禁用视觉自动识别，不允许回滚到文案 API key。

## 6. 需要用户确认的唯一前置条件

实施前必须确认本地视觉运行时、模型名和部署位置。由于本机 920M 无法支撑常规现代 VLM GPU 推理，该选择会直接决定是否接受 CPU 慢速推理，或使用已批准的局域网 GPU 主机。在确认前暂停业务代码修改。

## 7. 完成定义

- 视觉识别代码和测试中不再存在对文案 API key 的引用或回退。
- 公网断网时，本地视觉服务仍能完成固定样本识别。
- 本地服务失败时有明确、可追踪的失败状态，不静默写入 0 个字段。
- `image_prompt_template` 中文提示词主体的固定哈希测试通过。
- 新增代码文件已按 `app/vision/` 职责分类，并具有中文模块和函数注释。
