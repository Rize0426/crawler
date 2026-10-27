# 架构迁移验证结果

## 已完成

- 规则中心归入 app/rule_center，命令参数保持不变并统一通过模块入口执行。
- Web/worker 与单图共用的商品流程能力归入 app/pipeline，并拆出 stages、search、ranking、
  detail_budget 和 detail_enrichment；独立商品流水线 CLI 已移除。
- Amazon 适配器、浏览器采集器和图片 URL 规则归入 app/product_sources/amazon。
- API handler 已按批次创建/列表、商品、导入、批次工作流、产物和单图任务拆分；main.py 直接注册域 router，旧 routes.py 仅保留兼容聚合。
- app 与测试均不再导入根目录兼容模块，旧 Python/BAT 入口已删除。
- .gitignore 已覆盖实际 runtime-logs、前端构建产物、缓存、日志和规则 SQLite；docs 仅纳入
  已分类的 architecture、development 和 operations 文档。

## 聚焦回归

- 规则中心：4 passed。
- 流水线、单图、商品数据源与 Amazon 浏览器采集：109 passed，2 subtests passed。
- 规则中心、Amazon 采集和单图流程的正式模块命令均可用；商品批次由 Web/worker 执行。

## 完整门槛

- 后端：265 passed，30 subtests passed；与迁移前基线一致。
- 前端：lint、type-check、21 个 Vitest 用例和生产 build 全部通过。
- Compose：基础配置与淘宝浏览器 override 均通过 config --quiet。
- 导入与入口：API、worker、pipeline 共享模块、单图、数据源和规则中心均可导入。
- 静态语法：compileall 与新增模块 py_compile 通过。
- 差异检查：git diff --check 通过。

已知非阻塞项：后端仅剩 Starlette 测试客户端内部的 1 个弃用警告，不影响生产运行；
Ruff 未安装，但它只属于可选的开发期静态检查工具。前端已通过路由懒加载和 Element Plus
按需导入消除大于 500 kB 的主 chunk 提示，当前最大 JavaScript chunk 约 157 kB。
