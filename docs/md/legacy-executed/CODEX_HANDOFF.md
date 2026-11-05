# Codex 项目交接与待解决问题清单 (Handoff & Pending Issues)

> **致接手的开发人员 / Codex Agent**：
> 本项目已打通“**初始样例 -> 亚马逊数据采集 -> 真实爆品 Top 10 筛选 -> GPT 文案优化 -> 批量导入 Excel 自动填充**”的端到端全自动闭环，去除了所有控制台交互打断。
> 在新环境中继续开发前，请务必先仔细阅读以下**环境重配指南**与**剩余待解决问题**。

---

## 零、给 Codex / 新环境开发者的第一句话（环境必须重新配置！）

> [!CAUTION]
> **绝对不要直接使用压缩包中带过来的 `.venv` 虚拟环境！**
> Python 虚拟环境硬编码了生成机器的用户绝对路径（之前曾因旧路径导致 `No Python at '...'` 致命错误）。在任何新机器/新目录下，**第一件事必须是重建本地虚拟环境**。

### 新环境初始化步骤（PowerShell 命令）：

```powershell
# 1. 确保进入项目根目录
cd e:\crawler   # 根据实际路径调整

# 2. 如果存在旧的 .venv，先删除
Remove-Item -Recurse -Force .venv -ErrorAction SilentlyContinue

# 3. 使用本机 Python (推荐 3.12 或 3.13) 重新创建虚拟环境
python -m venv .venv

# 4. 激活并安装项目依赖
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 5. 安装 Playwright 浏览器内核 (Chromium)
.\.venv\Scripts\playwright.exe install chromium
```

> **注意**：爬虫优先检测并使用本机的 Google Chrome（`C:\Program Files\Google\Chrome\Application\chrome.exe`）；若本机未装 Chrome，会自动降级使用 Playwright 刚下载的 Chromium，两者均已通过验证。

---

## 一、目前已跑通与固化的核心架构 (Current Status)

主执行入口：`run_pipeline.py`

1. **种子文案解析**：自动从 `Amazon_Listing_Copy_CN_EN.txt` 中提取 `【Suggested Title | English】`，提炼核心词 `star wand` 并组合拓展词。
2. **数据源回退**：优先探测内网 ES（`http://192.168.1.5:9277/ecom_amazon`）；3 秒不可达或不足 10 条时，**自动无缝启动本机 Chrome 爬虫抓取 Amazon US**，无需人工干预。
3. **爬虫完整度**：已清洗 DOM 脚本与模态框噪音，抓取 30 款候选商品，**标题、五点描述、长描述、评分、评论数、BSR、轮播图 URL 提取率 100%**。
4. **真实 Top 10 筛选**：结合月购销量分位（35%）+ 评论数对数（25%）+ BSR（25%）+ 评分（15%）+ 多模态空间轮廓网格特征（五角星手柄形状），筛选真实高置信度大爆款。
5. **GPT Listing 优化**：已成功打通，独立封装在 `optimize_listing()`，生成高质量 5 点、标题、长描述和搜索词。
6. **Excel 自动回填**：自动读取 `批量导入模板.xlsx`，填充数据后导出为 `output/run-.../批量导入结果.xlsx`。

---

## 二、剩余待解决问题汇总 (Pending Issues to Resolve)

### 1. 阿里云 OSS 接入与图片 HTTPS URL 回填
- **现状**：目前生成的图片和样例图使用的是本地绝对文件路径（如 `E:\crawler\initial-samples\图片1.jpg`），可以用于本地预览，但目标平台批量导入时必须要求**公网可匿名访问的长期 HTTPS URL**。
- **待办任务**：
  1. 在 `requirements.txt` 中引入 `oss2`（阿里云 OSS 官方 Python SDK）；
  2. 在 `.env` 中增加 OSS 相关凭据配置：
     ```dotenv
     OSS_ACCESS_KEY_ID=your_access_key_id
     OSS_ACCESS_KEY_SECRET=your_access_key_secret
     OSS_BUCKET_NAME=your_bucket_name
     OSS_ENDPOINT=oss-cn-hangzhou.aliyuncs.com
     OSS_CUSTOM_DOMAIN=https://img.yourdomain.com  # 可选，若绑定了自定义域名CDN
     ```
  3. 编写 `upload_to_oss(local_path: Path) -> str` 模块：
     - 使用文件的 SHA-256 哈希命名（如 `products/star_wand/a1b2c3d4.jpg`），避免重复上传；
     - 上传后拼接返回公网 HTTPS URL；
  4. 修改 `write_import_draft()`：将返回的 OSS HTTPS URL 回填到表格的“主图 URL”（第 4 列）、“轮播图”（第 17 列）、“详情图”（第 18 列）。

---

### 2. 生图 API 确定与权限开通
- **现状**：
  - 本次使用 `.env` 中的 key 测试生图时，接口明确返回：
    `HTTP 403: {"error":{"message":"Image generation is not enabled for this group","type":"permission_error"}}`
  - 证明当前 API Key 所在的分组**未开通图像生成工具/模型权限**。
  - 目前代码中已实现平滑降级（`degraded: true`），生图失败时会将 4 个模块的提示词完整写入 `prompts/` 目录，不会阻断流程崩溃。
- **待办任务**：
  1. 向 API 提供方申请开通该 Key 对应分组的生图（Image Generation）权限；
  2. 或者换用其他支持图像生成的 API 渠道（如官方 OpenAI DALL-E 3、Midjourney 代理、Flux 或智谱/火山等图像接口）；
  3. 若接入其他生图 API，只需在 `run_pipeline.py` 的 `generate_detail_image()` 中适配请求与响应解析格式（提示词规范、参考图输入和 16:9 裁切逻辑代码已全部现成）。

---

### 3. Excel 导出缺失业务字段的确认与配置化
- **现状**：目前使用的 `批量导入模板.xlsx`（22 列）中，部分商业属性目前是占位符或暂未填入。
- **待办任务**：
  必须与业务运营人员确认以下字段的取值规则，避免由 GPT 随意编造：
  - **类目 ID (Category ID)**：模板第 3 列（目前是样例值 `7649`）；
  - **品牌 ID (Brand ID)**：模板中关联的品牌 ID（目前是 `1076`）；
  - **售价 (Price)**：实体 3D 打印成品的销售定价（模板第 15 列）；
  - **库存数量 (Stock / Inventory)**：初始上架库存（模板第 16 列）；
  - **商品重量 (Weight)**：物流计费重量（模板第 5 列，目前填写的样例重 `0.6`）；
  - **多 SKU 变体展开**：如果一个 SPU 下有多个颜色或尺寸变体，需要按照模板规则写入多行还是单行逗号分隔。
  - **推荐实现**：在根目录下创建 `product_config.yaml` 或直接在种子 TXT 属性区指定真实商业参数，脚本读取后精准回填，彻底达到 `platform_import_ready = True`。

---

### 4. 内网 Elasticsearch（可选）
- **现状**：`http://192.168.1.5:9277/ecom_amazon` 在当前环境不可达，已设置 3 秒超时并自动降级为浏览器爬虫。
- **说明**：如果新开发机处于公司内网或开启了特定 VPN，该接口可能恢复正常。代码已做好兼顾，无需额外改动，有数据时会自动读取 ES，无数据时会自动爬虫。

---

## 三、快速测试与验证常用命令

1. **一键运行完整流程（全自动）**：
   ```powershell
   .\.venv\Scripts\python.exe .\run_pipeline.py
   ```

2. **秒级复用已爬取的数据测试生图与 Listing（无需重新抓取亚马逊）**：
   ```powershell
   .\.venv\Scripts\python.exe .\run_pipeline.py --products-json .\output\run-20260914-195101\relevant_candidates.json
   ```

3. **仅测试 API 模型连通性与权限**：
   ```powershell
   .\.venv\Scripts\python.exe .\api_model_probe.py
   ```

4. **单测爬虫抓取（支持实时弹窗查看）**：
   ```powershell
   .\.venv\Scripts\python.exe .\amazon_browser_collect.py --pages 1 --details 5 --headed
   ```

5. **运行单元测试套件**：
   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   ```
