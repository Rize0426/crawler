# 商品工作台

商品工作台是一个通过浏览器使用的商品批次处理系统，主要提供“批次管理”和“单图生图”两类功能。
系统由 PostgreSQL、Redis、FastAPI、Dramatiq worker 和 Vue 前端组成，日常使用以 Docker 部署后的网页为入口。

## 页面功能

### 批次管理

1. 新建批次，选择 Amazon 或淘宝数据源、图片文案语言和目标模板。
2. 导入 TXT、JSON、ZIP/RAR 文件，或在页面中手工维护商品和 SKU。
3. 检查商品字段、图片角色、SKU 关联和模板必填项。
4. 确认并运行批次，worker 依次执行候选采集、筛选排序、文案生成、生图、OSS 上传和 Excel 导出。
5. 在执行进度、生成图片和产物区域查看结果，失败商品可以单独重试。
6. 下载批量导入结果、仅通过校验的数据和其他审计产物。

批次执行期间会锁定本次确认的输入，避免修改中的草稿影响正在运行的任务。

“跨境电商 · 妙手英文模板”沿用妙手商品表单，固定英文文案，按参考导入表导出 22 列 XLSX。
商品标题、描述、规格和图片文字字段经过英文转换及风险宣称筛查；翻译失败或检查未通过时阻止导出可导入行。
跨境表单只维护“商品属性”，同时用于导出商品描述和生图事实；手动清空后保持空白。
历史商品缺少属性字段时沿用已有描述，重量未填写时默认 1 kg，已填写或手动清空的重量保留。
未使用的字段保持空白，“产品主图”和“详情图”均按固定顺序填写全部六张图片地址。
六张图片统一生成 1024×1024，每张不超过 2,000,000 字节；上传及导出前检查实际文件，
旧版小图、非正方形图片及超大文件需要重新生成。
跨境定价默认使用 CNY，可手动切换 USD；独立使用 96.56% 初始毛利率，先按美元 .99 规则计算；导出 CNY 时再换算并应用人民币 .99 规则。
汇率初始值 6.6644 为可编辑的参考参数，不自动获取实时汇率。74×65×75 mm 示例为 USD 8.99 或 CNY 59.99。
风险词检查覆盖常见宣传、医疗、安全、环保、认证及商标风险表达，具体平台规则仍需在发布时审核。

抖音妙手批次完成时同时输出抖音 XLSX 和小红书妙手 ZIP，两份产物独立校验；
小红书字段或打包失败不会阻止抖音产物。结果中心可保存本批次的小红书公共信息，
不要求在创建批次时填写。当前沿用样包临时值：品牌“奇思”、类目“家居饰品 > 摆件类 > 桌面摆件”、
运费模板“偏远不包邮不可寄”、物流方案“自制物流模板（萝岗万达）”、尺码“XL”、重量1000g、支持七天退货。
尺码只是平台规格值，不从商品毫米尺寸推导；可批量修改，也可在商品表单单独覆盖小红书类目、品牌和尺码。
商品属性复用现有描述，售价和库存复用当前 SKU；每个商品仅缺失库存时使用100，库存0保留。
库存不作为公共信息设置，也不写入 Excel 的批量值行；旧批次的公共库存设置不再生效。
颜色优先读取明确 SKU 颜色，不把组成色拆成变体；多颜色商品在未提供逐色图片映射时单独阻塞。
每包包含一个 Excel 和各 SPU 图片目录：“商品图片”依次为图文主图、白底主图；
“电脑版商品详情图”和实际颜色名称目录依次为图文主图、白底主图、01、02、03、04。
超过100个商品或300M时按整商品分包。结果中心按商品合并阻塞原因，并区分抖音和小红书问题。
公共信息或商品数据修改后需点击重新导出，旧小红书包停止下载，不重新请求生图。
升级部署需先执行 `alembic upgrade head`，增加批次导出配置字段。

妙手批次提供独立的“商品处理”入口，可选择多张参考图归为一个商品，或每张图片各建一个商品。
此入口使用视觉服务的地址与密钥，默认只请求 `gpt-5.6-terra`；
可通过 `AIHUB_PRODUCT_PROCESSING_MODEL` 单独配置模型，不使用备用模型。
使用独立商品识别服务时，在本机 `.env` 成对填写 `AIHUB_PRODUCT_PROCESSING_BASE_URL` 与
`AIHUB_PRODUCT_PROCESSING_API_KEY`；均留空时沿用原视觉服务。地址支持完整端点，
例如 `https://api.trizhi.com/v1/chat/completions`，会自动使用 Chat Completions 格式。
仅填写 `/v1` 根地址时，用 `AIHUB_PRODUCT_PROCESSING_API_STYLE=chat_completions` 指定协议。
这些配置不影响白底图、详情图生图或普通文件导入。
修改配置后需要更新 API 和 worker 容器，等待进行中的任务结束再重启。
名称只取整张参考图中主标题区域里字号最大且相同的全部文字，按字号变化拆分文字片段后筛选，
不把同一行或分隔符后较小的副文案并入名称；没有分隔符时也按字号区分，最大字号在分隔符右侧时照常选取。
仅去掉开头的日期或数字编号，保留其余原有措辞，不按外观改写品类；原始文字和各片段字号随提取结果保存。
功能只提取“动作故事”分块：记录分块位置、原文和按顺序的动作事实，由这些事实组成最终功能；
其他分块仅可辅助辨认部件或排除误读，不补充用途。找不到可读的动作故事时功能留空。
标题和动作故事的文字、位置随提取结果保存，旧任务重试仍复用已有缓存，不会自动重新识别。
此外识别明确标注的尺寸、设计灵感和主体占比最大的一个颜色，程序为名称添加“3D打印”前缀、
生成商品ID与SKU编码、固定库存100，并按长×宽×高÷1000计算体积（cm³）。
人民币生产成本为体积×0.005714，理论售价为成本÷0.16（目标毛利率84%、不打折）。
成本与理论售价使用 Decimal 保留精度；理论售价先按分四舍五入，小数部分大于0.20时取当前整数+.99，
否则取前一整数+.99，最低0.99元。尺寸超过150mm仍按体积计算，缺少完整尺寸时价格留空。
商品处理生成的商品在尺寸修改、保存及妙手导出时由服务端重新计算全部 SKU 的价格；
前端预览共用服务端计算接口，展示成本、理论售价、最终售价及实际毛利率，售价不能单独修改。
旧商品处理草稿读取时按新规则计算，下次保存或运行时持久化；现有 TXT/DOCX 导入不执行这些规则。
白底图先定位完整主体（包含底座和配件），再通过当前生图服务保留质感地去除背景和图文。
原始参考图保存为详情图，白底图填入主图并由后续六图流程复用。成功阶段和编号落盘保存，
失败后可在任务记录上重试；回填和重试已完成阶段不重复请求视觉服务。结果为可编辑草稿，需人工审核。
生图默认不设置备用模型，瞬时故障自动重试使用 `AIHUB_IMAGE_MODEL`；默认最多请求三次。
如显式配置 `AIHUB_IMAGE_FALLBACK_MODEL`，网络超时按主模型、备用模型、主模型顺序重试；
普通 HTTP 404（例如 `{"detail":"Not Found"}`）视为接口或配置问题，首次失败即停止，不切换协议或备用模型。
仅当上游结构化错误码明确为 `model_not_found`、`model_unavailable`、`channel_unavailable` 或
`no_available_channel` 时，才在请求预算内切换一次已配置的备用模型；备用仍返回 404 就停止。
任意一次成功即停止。完整端点地址不会重复拼接 `/images/edits`。
处理中可点击任务右侧的“取消商品处理”叉号。取消后不会回填或继续请求，已发出的上游请求可能仍需等待返回，
且上游费用不保证撤回。取消记录不阻塞同批其他商品执行；后台确认退出后可删除记录并重新上传。
后台进程意外退出时，通过会话锁识别中断并显示失败和重试入口，保留已识别字段、编号和成功图片。

商品处理会从原图保存“动作故事”区域的独立动作参考，只传入03功能图及其主体复核。
主商品身份、固定结构和配色仍由白底主图决定；辅助动作示意只允许复现原图证实的状态，
证据不清晰时只写动作描述。主图、01、02、04均不接收动作参考。
普通文件导入不会启用此例外，不能通过表单字段将导入商品切换到动作参考模式。
删除对应原始图片后不再使用动作证据。新处理和有动作故事缓存的处理任务重试会保存此证据，
此前已完成且未保存动作参考的商品仍按主图状态规则生成。

Amazon 浏览器兜底随 worker 自动启动，无需另开服务。Chromium 单次启动最多等待30秒，
仅启动超时重试一次；搜索的90秒预算从页面就绪后开始计算。搜索/详情子进程分别最多等待
180/150秒，启动尝试耗时与失败原因记录在 `browser_audits.json` 的 `browser_launch_attempts`。
Amazon 搜索返回 HTTP 错误、错误页面或访问验证时会记录实际原因。抓取失败、同类候选全部被排除、
参考图下载或筛选失败时，详情图改为仅依据用户商品原图和已确认事实生成，
原因记录在 `reference_generation_fallback.json`，不采用无关商品充数。
Amazon 搜索在共享 Redis 中串行运行；遇到访问验证或 HTTP 429/503 后，
默认冷却 900 秒（`AMAZON_RISK_COOLDOWN_SECONDS` 可配置），冷却期间不再请求搜索页。
Redis 不可用时停止浏览器搜索，避免失去共享保护后并发请求。冷却只能降低重复触发风险，
不能保证 Amazon 不再返回验证页。`ecom_query_audit.json` 会区分 ES 零命中与请求失败。
检索保留核心查询，并在原有查询预算内使用副标题或同品类参考词作为备选，不放宽候选相关性要求。
单图服务的图片重试复用已记录的原图生成模式，不重复采集同一批失败候选。
01生活场景图不添加文案；04最上方固定为“尺寸与规格”（英文为 `Dimensions & Specifications`），不展示商品标题。
普通生图失败和已成功图片的主动重生仍沿用原有范围；成功图片、白底图、字段和编号继续保留。
兼容旧任务的空候选审计记录，重试时由 worker 同时重置阶段状态与相关缓存。

### 单图生图

1. 选择 Amazon 或淘宝数据源以及中文或英文图片文案。
2. 上传 JPG、JPEG、PNG 或 WebP 商品图片。
3. 可选填写商品标题、名称和补充信息。
4. 提交后查看识别、参考素材采集、参考图筛选、生图和 OSS 上传进度。
5. 完成后预览、复制地址或下载生成图片；失败槽位可以重试。

## 服务与端口

| 服务 | 默认地址 | 用途 |
| --- | --- | --- |
| 网页工作台 | http://127.0.0.1/ | production profile 的统一入口 |
| 前端 | http://127.0.0.1:5173/ | 基础 Compose 或前端直接访问 |
| API | http://127.0.0.1:8000/ | FastAPI 服务 |
| 健康检查 | http://127.0.0.1:8000/health | 返回 status: ok |
| 淘宝登录桌面 | http://127.0.0.1:6080/vnc.html?autoconnect=true | 人工维护淘宝登录态 |

VM 部署时不要直接开放 PostgreSQL、Redis 或 noVNC 到公网。noVNC 应只绑定本机并通过 SSH 隧道访问。

## 配置

首次部署先创建 .env：



~~~powershell
Copy-Item .env.example .env
notepad .env
~~~

Linux：

~~~bash
cp .env.example .env
vi .env
~~~

至少检查以下配置：

- POSTGRES_PASSWORD：首次创建数据库卷前设置强密码。
- AIHUB_BASE_URL、AIHUB_API_KEY、AIHUB_TEXT_MODEL：文案生成服务。
- AIHUB_IMAGE_BASE_URL、AIHUB_IMAGE_API_KEY、AIHUB_IMAGE_MODEL：生图服务。
- AMAZON_ES_URL：Amazon 内网候选检索地址。
- OSS_ACCESS_KEY_ID、OSS_ACCESS_KEY_SECRET、OSS_BUCKET_NAME、OSS_ENDPOINT：需要上传 OSS 时填写。
- TAOBAO_PROFILE_VOLUME：淘宝持久化浏览器 Profile 卷名，默认 taobao_profile。

.env、淘宝登录态、运行日志和任务产物不得提交到 Git。数据库卷创建后修改 .env 中的 PostgreSQL 密码，不会自动修改已有数据库用户密码。

### API 与模型分工

下表中的模型名称仅为示例，以本机 `.env` 中实际填写的值为准；不要将真实密钥写入 README。

| 功能 | 地址与密钥 | 模型配置 | 负责的任务 |
| --- | --- | --- | --- |
| 生图 | `AIHUB_IMAGE_BASE_URL`、`AIHUB_IMAGE_API_KEY` | `AIHUB_IMAGE_MODEL`；可选备用 `AIHUB_IMAGE_FALLBACK_MODEL` | 商品白底图及需调用生图服务的商品详情图；备用模型留空时，重试继续使用主模型。 |
| 图片理解与审核 | 共用生图的地址与密钥 | `AIHUB_VISION_PRIMARY_MODEL`（例如 `gpt-5.6-sol`）、`AIHUB_VISION_FALLBACK_MODEL`（例如 `gpt-5.6-luna`） | 单图商品识别、导入图片分类、候选商品与参考图筛选、详情图事实文案规划，以及生成图主体一致性审核；主模型失败时尝试视觉备用模型。 |
| 商品处理识别 | `AIHUB_PRODUCT_PROCESSING_BASE_URL`、`AIHUB_PRODUCT_PROCESSING_API_KEY` | `AIHUB_PRODUCT_PROCESSING_MODEL`（例如 `gpt-5.6-terra`） | 从商品图片提取标题、尺寸、颜色、主体及动作等信息；识别模型不使用上述视觉主备模型。 |
| 通用文本与翻译 | `AIHUB_BASE_URL`、`AIHUB_API_KEY` | `AIHUB_TEXT_MODEL`、可选 `AIHUB_LIGHT_TEXT_MODEL` 和文本备用模型 | 商品文案生成、发布字段翻译、英文检索词转换等文本任务；部分检索词转换在文本主通道失败后也会尝试视觉模型。 |

视觉模型的名称虽然单独配置，**地址与密钥仍与生图共用**：修改 `AIHUB_IMAGE_BASE_URL` 或
`AIHUB_IMAGE_API_KEY` 也会切换视觉请求的服务。生图请求使用配置地址下的 `/images/edits`，
视觉识别与审核使用该地址下的 `/responses`；应确认服务商支持相应接口及所填模型。
若未配置生图地址或密钥，程序会分别回退到通用文本地址或密钥。

商品处理的独立地址和密钥需要成对填写；均留空时使用上述共用的视觉服务地址和密钥。
部分文本备用通道未单独配置地址或密钥时，也会使用生图服务配置，因此更换生图服务可能影响这些备用请求。
修改 `.env` 后需重新创建相关 Docker 服务才能让容器读取新配置。

Amazon 导入的 Listing 翻译、英文检索词转换和文案优化支持主备通道。主通道使用 `AIHUB_BASE_URL`、`AIHUB_API_KEY` 和文本模型；可通过 `AIHUB_TEXT_FALLBACK_MODELS` 配置同地址的备用模型。独立备用通道使用 `AIHUB_TEXT_FALLBACK_MODEL`，地址与密钥分别取 `AIHUB_TEXT_FALLBACK_BASE_URL`、`AIHUB_TEXT_FALLBACK_API_KEY`，未设置时取生图服务的地址与密钥；`AIHUB_TEXT_FALLBACK_API_STYLE` 支持 `responses` 和 `chat_completions`。翻译响应不完整时继续补齐缺失项，已有英文值保留。新调用审计会记录请求域名、端点、模型、响应 ID 和尝试结果；旧记录缺少的请求域名无法由当前配置追溯补齐。

通用文本主通道使用 `chat_completions`，地址可填写 `/v1` 根地址或完整的 `/v1/chat/completions` 端点。要复用商品处理服务，将 `AIHUB_BASE_URL`、`AIHUB_API_KEY`、`AIHUB_TEXT_MODEL` 分别填写为商品处理服务的地址、密钥和模型（例如 `https://api.trizhi.com/v1`、已有商品处理密钥、`gpt-5.6-terra`）。密钥需填写实际值，不要写 `${AIHUB_PRODUCT_PROCESSING_API_KEY}`，本地配置读取不会展开变量引用。将 `AIHUB_LIGHT_TEXT_MODEL` 留空即可复用主模型，`AIHUB_TEXT_FALLBACK_MODELS` 留空即可取消原网关的同通道备用模型。独立备用通道和视觉、生图服务仍由各自配置控制。

商品处理诊断同时输出到 worker 日志和 `/data/storage/batches/<批次ID>/imports/<导入ID>/prepared/processing-diagnostics.jsonl`。每条记录包含时间、批次与导入 ID、阶段和耗时；请求记录包含网关域名、端点、模型、尝试次数、字节数、超时设置，以及上游返回的请求 ID（若提供）。生图记录和 `image-result.json` 另外保存 `request_url`（协议、域名、端口和完整路径，不含用户凭据、查询参数和片段）。阶段区分队列等待、识别图片预处理、识别并发槽位、HTTP 请求、结果校验、主体裁剪、白底生图槽位等待、解码保存和重试间隔。`http_open` 包含 DNS、连接/TLS、上传和等待响应头，`http_read` 是读取响应体，`http_decode` 是 JSON 解码；不能仅凭 `http_open` 将耗时完全归因于模型计算，需结合上游请求 ID 排查。日志不记录密钥、提示词、图片编码或响应正文。失败与重试会保留记录，命中已有识别或白底图缓存也会明确标记。

识别 Schema 校验失败时，诊断事件记录完整字段路径、错误类型及具体规则原因；动作原文不匹配时还会指明步骤和证据索引（从 0 起）。模型原始输出、解析结果、当次 Schema 和全部校验错误单独保存在同一任务目录的 `recognition-validation-failure-<随机ID>.json`，日志通过 `failure_artifact` 指向此文件。该文件包含商品原文，仅用于受控排障，不应公开或纳入常规日志采集。历史任务若未保存失败原文，无法从旧日志还原；部署此修改后新发生的 Schema 失败才会生成文件。不会放宽证据规则或猜测、丢弃不合格动作以绕过校验。

跨境商品处理顺序为：识别并校验中文事实、建立字段草稿、生成白底主图，再按跨境模板翻译英文，最后回填商品。翻译请求包含风险词筛查要求（夸大宣传、医疗疗效、安全/环保/认证宣称及第三方商标等），返回值还会经过本地风险词与英文格式校验；这是项目内置规则，不代表覆盖所有平台的完整政策。整份文案通过后才替换发布字段，失败保留中文及原文快照。

跨境翻译每轮最多请求 3 次：优先依次使用已配置的主备文本通道，通道用完后在最后一个通道内重试。连接故障、429/5xx 和文案校验失败自动重试（默认间隔 1、2 秒）；校验重试会携带具体字段与原因。401/403/404 等配置类错误不重复请求同一通道，但可以继续尝试已配置的下一通道。无配置时直接保留中文并显示失败。批次审核的跨境商品表单提供“重新翻译”，提交当前表单并仅重跑翻译，支持旧失败商品，不重新识别或生图；执行中及版本冲突时拒绝重译。重译失败仍保存当前文案和错误，按钮可再次使用。

所有导入、草稿保存及人工重译调用的跨境翻译日志位于 `/data/storage/batches/<批次ID>/translations/<商品ID>/translation-diagnostics.jsonl`。每次调用的原文、请求提示词、模型响应及校验详情另存同目录 `translation-attempt-<随机ID>.json`，不含 API Key 和鉴权头；这些文件包含商品内容，只应用于受控排障。商品 `form_data._publication_copy_audit` 保存本轮模型、渠道、脱敏地址、响应 ID、耗时、逐次错误、文件名和日志路径，`_crossborder_copy_error` 保存最终失败原因。首次商品处理时，导入摘要也保存 `publication_copy_adapter`。手动重译由 API 执行，进程日志查看 `api`；首次导入查看 `worker`。

妙手模板导入只区分商品主图和详情图。若只有一张输入图片的文件名包含“主图”，直接采用该标记，其余归为详情图，跳过远程视觉请求且不核验主体一致性；多张或没有命中时，由视觉模型选择至多一张主图。视觉请求不再提取尺寸、SKU 或商品文案，商品字段继续由文本导入流程提供。此规则不改变 Amazon 模板的分类、图片资产表单或 XLSX 映射。

妙手视觉请求默认使用 `AIHUB_MIAOSHOU_VISION_DETAIL=low`，仅发送长边最多 `1024` 像素的 JPEG 副本，原图不变。需要辨认细小文字或水印时可改为 `high` 或 `auto`；缩略图长边由 `AIHUB_MIAOSHOU_VISION_MAX_EDGE` 控制，允许 `512` 到 `2048`。`AIHUB_VISION_RETRIES=0` 可以减少失败后的等待，但也会减少临时故障的重试机会，并不加快正常请求。

## Windows 本机 Docker

以下命令在项目根目录执行。首次部署需要 Docker Desktop 和 Docker Compose v2。

### Amazon 或基础模式

~~~powershell
docker compose config --quiet
docker compose up -d --build
docker compose ps
Invoke-RestMethod http://127.0.0.1:8000/health
~~~

访问 http://127.0.0.1:5173/。基础模式适合 Amazon 批次，或使用 storage-state JSON 的临时淘宝环境。

### 淘宝持久登录模式

淘宝正式采集推荐使用 Linux Chromium 持久 Profile。登录维护容器和正式 worker 不能同时打开同一个 Profile。

首次创建外部卷：

~~~powershell
docker volume create taobao_profile
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
~~~

停止 worker 并启动登录桌面：

~~~powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance up -d --build taobao-login
~~~

打开 http://127.0.0.1:6080/vnc.html?autoconnect=true，在 Chromium 中完成登录，并确认淘宝搜索页和商品详情页可正常打开。随后优雅停止维护容器，让 Chromium 写回 Profile：

~~~powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance stop -t 60 taobao-login
~~~

启动完整工作台：

~~~powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production up -d --build
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps
Invoke-RestMethod http://127.0.0.1:8000/health
~~~

访问 http://127.0.0.1/。需要重新登录时，必须先停止 worker，再启动 taobao-login。

## Linux 虚拟机 Docker

示例项目目录为 /opt/crawler。

~~~bash
cd /opt/crawler
cp .env.example .env  # 仅首次部署
vi .env
docker volume create taobao_profile
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
~~~

首次登录或登录失效时：

~~~bash
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance up -d --build taobao-login
~~~

在本机建立 SSH 隧道：

~~~text
ssh -L 6080:127.0.0.1:6080 root@虚拟机地址
~~~

打开 http://127.0.0.1:6080/vnc.html?autoconnect=true 完成登录，然后在 VM 停止维护容器并启动生产服务：

~~~bash
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance stop -t 60 taobao-login
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production up -d --build
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps
curl -fsS http://127.0.0.1:8000/health
~~~

生产环境通过 VM 地址或已配置的反向代理访问网页。防火墙只开放实际需要的 Web/SSH 端口。

## 更新部署

更新前暂停提交新任务，并等待正在运行的商品和图片任务结束。不要删除数据库、任务文件或
淘宝登录态卷。API、worker 和前端应从同一份代码构建；API 启动时会自动执行 Alembic 数据库升级。

### Windows 本机 Docker（默认，不构建淘宝专用镜像）

在项目根目录执行。此流程直接构建当前工作区内容，不会拉取或覆盖本机代码：

~~~powershell
docker compose -f docker-compose.yml --profile production stop -t 60 worker image-worker
docker compose -f docker-compose.yml --profile production build api worker image-worker frontend
docker compose -f docker-compose.yml --profile production up -d
docker compose -f docker-compose.yml --profile production ps
Invoke-RestMethod http://127.0.0.1:8000/health
~~~

上述命令不加载淘宝浏览器 override，因此不会构建淘宝专用的 Xvfb/noVNC 镜像层。若不使用
production 反向代理，可去掉 `--profile production`；也可用 `docker compose up -d --build`
一次完成基础服务的构建和启动。

### Linux 虚拟机 Docker（默认，不构建淘宝专用镜像）

在虚拟机项目目录拉取已审核代码，然后使用基础 Compose 重建：

~~~bash
cd /opt/crawler
git pull --ff-only
docker compose -f docker-compose.yml --profile production stop -t 60 worker image-worker
docker compose -f docker-compose.yml --profile production build api worker image-worker frontend
docker compose -f docker-compose.yml --profile production up -d
docker compose -f docker-compose.yml --profile production ps
curl -fsS http://127.0.0.1:8000/health
~~~

此流程不构建淘宝专用的 Xvfb/noVNC 镜像层。若不使用 production 反向代理，可去掉
`--profile production`。确认 API、worker、image-worker 和 frontend 均运行正常后，再恢复任务提交。
需要淘宝持久化浏览器时，再单独按 `deploy/taobao-browser/README.md` 操作，不要将其 override
加入本次默认更新构建。

## 数据与停止服务

- PostgreSQL 数据保存在 Compose 数据卷中。
- Redis 使用 AOF 卷保存队列相关数据。
- API 和 worker 共享任务文件卷。
- 淘宝登录态保存在外部卷 taobao_profile。

停止服务但保留数据：

~~~powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production down
~~~

不要使用 down -v，也不要删除 taobao_profile、PostgreSQL 或任务存储卷，除非已确认不再需要其中的数据并完成备份。

## 排障

~~~powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production logs --tail=200 api worker frontend reverse-proxy
~~~

- 页面无法打开：确认 frontend 和 reverse-proxy 健康，检查 80/5173 端口占用。
- 页面可打开但任务不执行：确认 worker 和 Redis 正常，查看 worker 日志。
- 导入停在解析中：通常是 worker 未启动或 Redis 连接失败。
- 淘宝提示登录或风控：停止 worker，使用 taobao-login 人工检查；不要删除风险状态文件绕过冷却。
- Amazon 无候选：检查 AMAZON_ES_URL、网络访问以及浏览器采集日志。
- 生图或文案失败：检查对应 AIHUB 地址、密钥、模型和限流信息。
- OSS 未上传：检查 OSS 四项配置、Bucket 权限和公网 URL 可访问性。

## 发布前检查

~~~powershell
.\.venv\Scripts\python.exe -m pytest tests -q
Push-Location frontend
npm run lint
npm run type-check
npm test -- --run
npm run build
Pop-Location
docker compose config --quiet
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
git diff --check
~~~

Ruff 属于可选的开发期静态检查工具，不参与 Docker 运行链路；未安装不会影响 API、worker 或网页工作台。
