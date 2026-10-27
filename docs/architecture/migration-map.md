# 架构迁移映射

| 旧位置 | 新实现位置 | 兼容策略 |
| --- | --- | --- |
| main.py | app/rule_center/cli.py | 调用方改用 python -m app.rule_center，旧入口已删除 |
| scraper.py | app/rule_center/scraper.py | 调用方改用正式包路径，旧模块已删除 |
| database.py | app/rule_center/database.py | 默认 SQLite 路径和表结构不变 |
| diff_utils.py | app/rule_center/diff_utils.py | 调用方改用正式包路径，旧模块已删除 |
| RULE_CENTER_README.md | docs/operations/rule-center.md | 根文档保留导航和命令示例 |
| 商品流水线 CLI | 已移除 | 部署与运行统一由 Web API 和 worker 编排 |
| 流水线检索函数 | app/pipeline/search.py | stages 与单图工作流改用正式模块 |
| 批次创建与列表 API | app/api/batch_routes.py、app/api/batch_list_routes.py | URL、认证与批次摘要响应保持不变 |
| 单图任务与文件 API | app/api/single_image_routes.py | URL、认证依赖与 worker actor 保持不变 |
| 商品表单与图片 API | app/api/product_routes.py | 保持商品版本、批次锁和校验契约 |
| 批次导入 API | app/api/import_routes.py | 上传限制、内容去重、锁与 worker 派发契约不变 |
| 批次工作流 API | app/api/batch_workflow_routes.py | 保持运行、重试、取消、SSE 和维护行为 |
| 图片与产物 API | app/api/artifact_routes.py | 保持模板过滤、访问控制和下载 URL 契约 |
| 排序与视觉评分 | app/pipeline/ranking.py | 测试与业务直接导入正式模块 |
| 详情请求预算 | app/pipeline/detail_budget.py | 预算字段与上限不变 |
| Top1 详情补全 | app/pipeline/detail_enrichment.py | 仍只派发最终 Top1 |
| amazon_browser_collect.py | app/product_sources/amazon/collector.py | 调用方改用包路径或模块命令，旧入口已删除 |
| app/product_sources/amazon.py | app/product_sources/amazon/adapter.py | 包导入路径保持不变 |
| Amazon 图片 URL 规则 | app/product_sources/amazon/image_urls.py | 采集与单图流程共用 |

路由注册由 app/api/main.py 直接组合各业务域 router；app/api/route_support.py 仅提供共享依赖与辅助逻辑。
app/api/routes.py 暂保留兼容 facade，聚合域 router 并重导出 handler，生产入口不再依赖它。
商品流程仅保留 Web/worker 共用能力；旧 CLI 与兼容入口已删除。
