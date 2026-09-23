# Amazon US 商品研究、文案、生图与导出流程

项目正式入口是 `run_pipeline.py`。流程全程无 `input()` 或人工确认：

```text
初始样例
-> 内网 Elasticsearch 检索
-> 严格相关商品不足时使用本机 Playwright 搜索 Amazon
-> 抓取候选详情
-> 当前公开信号 Top 10
-> 生成 4 张详情营销图
-> GPT 优化 Listing
-> 图片上传阿里云 OSS
-> 按字段映射填写 Excel
-> 输出审计与阻塞报告
```

`mvp_pipeline.py` 仅是旧命令和旧导入的兼容入口。共享实现已经拆入 `app/`，新功能不得继续写入兼容文件。

## 项目结构

```text
app/
  assets/oss.py            # 图片校验、SHA-256 幂等 OSS 上传、公开 URL 验证
  export/excel.py          # CSV/Excel 输出、模板映射、导入前校验
  generation/images.py     # 图片提示词和图片 API 路由
  generation/text.py       # GPT Listing 生成及本地草稿回退
  config.py                # .env 读取和服务配置校验
  http_client.py           # JSON/Multipart HTTP 与有限重试
  models.py                # 统一商品模型
  paths.py                 # resources/ 相对路径解析
  product_utils.py         # 商品规范化和现有排名特征
  seed.py                  # 初始样例 TXT 解析
  validation.py            # 启动前文件、图片、模型和模板检查
resources/
  initial-samples/                # Listing TXT、素材说明和商品图片
  reference-images/                # 详情图视觉参考
  批量导入模板.xlsx
  import_mapping.json      # 版本化模板列映射
  image_prompt_template.txt # 跨商品复用的生图提示词模板
  image_modules.json       # 配置驱动的图片槽位与通用任务说明
  pipeline_config.json     # 非敏感路径配置
  product_facts.json       # 不允许 GPT 猜测的业务字段
tests/
output/
amazon_browser_collect.py
api_model_probe.py
mvp_pipeline.py
run_pipeline.py
```

代码使用项目相对路径。内网 Elasticsearch 地址由 `.env` 的 `AMAZON_ES_URL` 提供，不写死在 Python 代码中。浏览器查询必须由主流程根据 `Suggested Title | English` 动态传入。

生图模板和图片模块位于 `resources/`，不包含具体商品名称、尺寸、颜色、部件或场景。运行时会从当前初始样例动态注入标题、五点、描述和素材说明；更换商品不需要修改 Python 代码。

## 安装

```powershell
.\install.bat
```

或：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium
```

主要依赖为 Playwright、Pillow、openpyxl 和阿里云官方 `oss2` SDK。

## 单图生图 BAT 入口

将一张待处理商品图放入 `resources/single-image-input/`。该目录必须恰好包含一张
`.jpg`、`.jpeg`、`.png` 或 `.webp` 图片，然后运行：

```powershell
.\run_single_image.bat
```

也可以显式传入图片路径，便于保留默认目录中的测试素材：

```powershell
.\run_single_image.bat --input "D:\path\product.jpg"
```

该入口按“单图识别并生成英文商品描述 -> `ecom_amazon` 当前公开信号 Top1 ->
无结果时本机浏览器回退 -> 视觉模型从 Top1 候选中选择 3 张互补参考图 -> 使用现有
提示词模板生成 4 张图片”执行。结果保存在 `output/single-image/run-时间/`，不会上传
OSS。排障时可追加 `--headed` 显示回退浏览器，或追加 `--skip-images` 仅生成采集、
筛图和提示词审计产物。

## 配置

`.env` 保存敏感配置，并已由 `.gitignore` 排除。不要把实际 Key 写入代码、报告或 Excel。

```dotenv
AMAZON_ES_URL=http://internal-host/index

AIHUB_BASE_URL=https://text-service.example/v1
AIHUB_API_KEY=...
AIHUB_TEXT_MODEL=...
AIHUB_TEXT_FALLBACK_MODELS=...
AIHUB_TEXT_FALLBACK_BASE_URL=...
AIHUB_TEXT_FALLBACK_API_KEY=...
AIHUB_TEXT_FALLBACK_MODEL=...

AIHUB_IMAGE_BASE_URL=https://image-service.example/v1
AIHUB_IMAGE_API_KEY=...
AIHUB_IMAGE_MODEL=...

OSS_ACCESS_KEY_ID=...
OSS_ACCESS_KEY_SECRET=...
OSS_BUCKET_NAME=...
OSS_ENDPOINT=oss-cn-region.aliyuncs.com
OSS_OBJECT_PREFIX=products
OSS_PUBLIC_BASE_URL=https://optional-custom-domain.example
OSS_OBJECT_ACL=
```

备用文本地址和密钥留空时，`AIHUB_TEXT_FALLBACK_MODEL` 默认复用独立生图 API
的地址与密钥，但仍通过 `/chat/completions` 调用文本模型。

`OSS_PUBLIC_BASE_URL` 可不填，此时使用 Bucket 标准 HTTPS URL。`OSS_OBJECT_ACL` 默认留空，程序不会修改对象 ACL；只有确实需要对象级 ACL 时才配置 `public-read` 等值。

## 业务字段

`resources/product_facts.json` 是 SKU、价格、库存等事实的唯一业务输入。这些值不会由 GPT 或示例模板补造。

```json
{
  "spu": "YOUR-SPU",
  "category_id": "TARGET-CATEGORY-ID",
  "weight_kg": 0.25,
  "package_dimensions_cm": "10*20*3",
  "brand_id": "TARGET-BRAND-ID",
  "size_template_id": "",
  "dangerous_goods_code": 1,
  "skus": [
    {
      "sku": "YOUR-SKU-01",
      "spec_1": "color:blue",
      "spec_2": "",
      "spec_3": "",
      "price": 19.99,
      "inventory": 100
    }
  ]
}
```

字段留空时仍会输出 Excel 草稿，但 `platform_import_ready=false`，具体缺项写入 `import_validation.json`。程序会先清空模板原有示例行，不会把示例 SPU、SKU、价格、库存或图片误当成真实数据。

## OSS 行为

1. 上传前使用 Pillow 验证图片可解码、宽高有效。
2. 计算 SHA-256，生成 `products/{spu}/{role}/{sha256}.{ext}` 对象名。
3. 对象已存在时直接复用，不重复上传。
4. 设置正确 MIME 和长期缓存头。
5. 上传后验证无需鉴权的 HTTPS URL。
6. 只有主图和 4 张详情图全部上传且公开可访问，图片字段才通过导入校验。

当前 OSS 配置已经使用合成测试图验证：写入成功、重复上传可复用、公开 HTTPS 返回 HTTP 200。测试没有上传真实初始样例图片。

## 运行

## 启动网页工作台

以下命令均在项目根目录 `D:\cmy\crawler` 的 PowerShell 中执行。

### 首次安装

```powershell
Set-Location D:\cmy\crawler
.\install.bat
Set-Location .\frontend
npm ci
Set-Location ..
```

### Docker 全栈启动（推荐）

Docker Engine 启动后，使用 Compose 一次启动 PostgreSQL、Redis、API、Dramatiq worker 和前端：

```powershell
Set-Location D:\cmy\crawler
docker compose up -d --build
docker compose ps
```

访问：

- 前端：<http://127.0.0.1:5173/>
- API 健康检查：<http://127.0.0.1:8000/health>

停止并删除 Compose 容器（保留命名卷）：

```powershell
docker compose down
```

### 本地 API/worker + Docker 数据库启动

如果 API/前端镜像暂时无法从 Docker Hub 下载，可以只用 Docker 启动 PostgreSQL 和 Redis，再用项目的 `.venv` 启动应用进程。先在一个终端执行：

```powershell
Set-Location D:\cmy\crawler
docker compose up -d postgres redis
docker compose ps
.\.venv\Scripts\alembic.exe upgrade head
```

然后分别打开三个 PowerShell 终端：

```powershell
# 终端 1：API
Set-Location D:\cmy\crawler
.\.venv\Scripts\uvicorn.exe app.api.main:app --host 127.0.0.1 --port 8000
```

```powershell
# 终端 2：Dramatiq worker
Set-Location D:\cmy\crawler
.\.venv\Scripts\dramatiq.exe app.worker.actors --processes 1 --threads 2
```

```powershell
# 终端 3：Vite 前端
Set-Location D:\cmy\crawler\frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

检查服务：

```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/v1/platform-templates
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5173/
```

关闭本地 API、worker、Vite 终端时按 `Ctrl+C`，然后停止 Docker 依赖：

```powershell
Set-Location D:\cmy\crawler
docker compose stop postgres redis
```

本次已验证的本地访问地址为 <http://127.0.0.1:5173/>；API `/health` 和模板接口均返回 HTTP 200。

完整流程：

```powershell
.\run.bat
```

显示本机浏览器：

```powershell
.\run.bat --headed
```

只保留本地图片，不上传 OSS：

```powershell
.\run.bat --skip-oss
```

本地数据离线回归：

```powershell
.\.venv\Scripts\python.exe .\run_pipeline.py --offline --products-json .\output\some-run\relevant_candidates.json --skip-visuals --skip-images --skip-copy --skip-oss
```

测试当前文案和图片 API：

```powershell
.\.venv\Scripts\python.exe .\api_model_probe.py
```

运行单元测试：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

网页工作台本地联调（需先启动 PostgreSQL、Redis、API 和 Dramatiq worker；缺少 worker 时导入会停在“等待解析”）：

RAR 导入除 Python 依赖 `rarfile` 外还需要系统解包后端；Docker 镜像已安装 `unar`，非 Docker 环境需确保 `unar`、`unrar` 或 `7z` 可从 `PATH` 调用。

```powershell
.\.venv\Scripts\uvicorn.exe app.api.main:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\dramatiq.exe app.worker.actors --processes 1 --threads 2
cd frontend
npm run dev -- --host 127.0.0.1
```

联调与压力脚本：

```powershell
.\.venv\Scripts\python.exe scripts\api_integration_smoke.py --drain-local
.\.venv\Scripts\python.exe scripts\pressure_smoke.py
```

第一条覆盖批次、商品、版本冲突、校验、确认、运行、worker 和产物下载；第二条
创建 20 商品批次并核对商品数、SKU 行数及 23 个批次/商品产物。脚本使用离线占位
阶段，不会调用采集、文案、生图或 OSS 外部服务。

## 输出

每次运行写入 `output/run-YYYYMMDD-HHMMSS/`：

- `preflight.json`：启动前配置和素材检查。
- `top10_current_public_signals.csv`、`top10.json`：本次商品详情综合排名。
- `images/*.jpg`：成功生成的图片。
- `optimized_listing.json`：生成或回退的 Listing。
- `oss_assets.json`：对象 Key、哈希、公开访问结果，不含凭证。
- `import_validation.json`：Excel 行数、映射版本和全部阻塞字段。
- `批量导入结果.xlsx`：按当前模板生成的草稿或可导入文件。
- `run_report.json`、`完整自动化流程问题报告.md`：完整运行摘要。

Top 10 不足会使运行失败。文案或图片失败时仍保留诊断和草稿；回退文案不能视为 GPT 优化成功。Excel 是否可直接导入由业务字段与 OSS 公网访问校验共同决定。

## 当前边界

- 阶段 0 和阶段 5 已实施。
- Amazon 采集可靠性、统一 Provider 与断点、语义图片向量、内容质量门禁和运行管理仍按 `docs/优化计划.txt` 后续实施。
- 当前 Excel 是现有业务平台模板，不是 Amazon 官方 Flat File。
- Amazon CAPTCHA/robot 页面只记录并回退，不实现验证码绕过。
