# 通用规则中心抓取器

规则中心按职责拆分：

- `app/rule_center/scraper.py`：Playwright 浏览器管理、动态侧栏展开、目录/正文解析、更新时间与指纹探针。
- `app/rule_center/database.py`：SQLite DDL、平台隔离、分类树、不可变版本快照和变更日志。
- `app/rule_center/diff_utils.py`：Markdown/HTML 转条款并用 `difflib` 生成中文增删改摘要。
- `app/rule_center/cli.py`：`--init` 全量初始化与 `--check-update` 增量巡检命令行。

## 安装

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

运行时需要 `playwright`；SQLite、HTML 基础解析、哈希和条款 Diff 使用 Python
标准库 `sqlite3`、`html.parser`、`hashlib` 与 `difflib`，不强制依赖
BeautifulSoup。仓库已有 `requirements.txt` 中的 Playwright 版本可直接复用。

## 运行

默认配置指向 Voghion 规则中心主页，初始化会遍历分类树下的全部规则，数据库默认写入平台无关的
`storage/rule_versions.sqlite3`：

```powershell
python -m app.rule_center --init
python -m app.rule_center --check-update
```

临时只抓取一条规则时使用 `--only-url`。它不会访问目录页中的其他规则，适合单独建立产品发布政策的版本基线：

```powershell
python -m app.rule_center --init --headed `
  --only-url "https://merchant.voghion.com/zh/%E4%BA%A7%E5%93%81%E5%8F%91%E5%B8%83%E6%94%BF%E7%AD%96-r-23210"
python -m app.rule_center --check-update --headed `
  --only-url "https://merchant.voghion.com/zh/%E4%BA%A7%E5%93%81%E5%8F%91%E5%B8%83%E6%94%BF%E7%AD%96-r-23210"
```

如果之前误抓过同一平台的部分规则，需要重建干净基线，可在初始化时显式加 `--reset-platform`。该参数会删除当前平台的规则、历史版本、Diff 和分类关联，默认运行不会删除任何数据：

```powershell
python -m app.rule_center --init --headed --reset-platform `
  --only-url "https://merchant.voghion.com/zh/%E4%BA%A7%E5%93%81%E5%8F%91%E5%B8%83%E6%94%BF%E7%AD%96-r-23210"
```

Voghion 默认通过 Playwright 页面上下文调用分类树、分页和详情接口，接口返回的规则 ID、更新时间和 HTML 正文会直接进入版本流程；接口不可用时才回退 DOM，并拒绝把 SSR 错误壳层写入数据库。当前站点对无头请求可能返回空白 HTTP 500，实际抓取建议加 `--headed`。

不同平台通过参数替换，不需要复制或改名代码目录：

```powershell
python -m app.rule_center --init `
  --platform another-platform `
  --start-url https://merchant.example.com/rules `
  --rule-pattern "(?:^|/)(?P<slug>rule-[A-Za-z0-9_-]+)$" `
  --db-path storage/rule_versions.sqlite3
```

也可以把 `platform`、`start_url`、`rule_url_pattern`、`sidebar_selectors` 和
`content_selectors`（以及需要跨域目录时的 `same_origin_only: false`）放进 JSON 文件后使用 `--config`。同一 SQLite 文件中以
`rules.platform` 隔离多个来源；规则历史版本不会被覆盖，变化时会在
`rule_changelog` 保存条款级摘要。

## 增量策略

巡检先读取目录条目的更新时间。时间戳与最新版本的 `source_updated_at` 相同
时只输出 `[SKIP]`，不会打开正文页。目录没有可比较时间戳时，抓取器先读取页面
声明的 `content_hash`/`sha256` 元数据；仍不可用时才解析正文并复用该快照计算
SHA-256。只有指纹变化才写入新版本并生成 Diff。
