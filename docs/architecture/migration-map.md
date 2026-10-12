# 架构迁移映射

| 旧位置 | 新实现位置 | 兼容策略 |
| --- | --- | --- |
| main.py | app/rule_center/cli.py | 调用方改用 python -m app.rule_center，旧入口已删除 |
| scraper.py | app/rule_center/scraper.py | 调用方改用正式包路径，旧模块已删除 |
| database.py | app/rule_center/database.py | 默认 SQLite 路径和表结构不变 |
| diff_utils.py | app/rule_center/diff_utils.py | 调用方改用正式包路径，旧模块已删除 |
| RULE_CENTER_README.md | docs/operations/rule-center.md | 根文档保留导航和命令示例 |
| run_pipeline.py | app/pipeline/runner.py | 调用方改用 python -m app.pipeline，旧入口已删除 |
| 流水线检索函数 | app/pipeline/search.py | stages 与单图工作流改用正式模块 |
| 排序与视觉评分 | app/pipeline/ranking.py | 测试与业务直接导入正式模块 |
| 详情请求预算 | app/pipeline/detail_budget.py | 预算字段与上限不变 |
| Top1 详情补全 | app/pipeline/detail_enrichment.py | 仍只派发最终 Top1 |
| amazon_browser_collect.py | app/product_sources/amazon/collector.py | 调用方改用包路径或模块命令，旧入口已删除 |
| app/product_sources/amazon.py | app/product_sources/amazon/adapter.py | 包导入路径保持不变 |
| Amazon 图片 URL 规则 | app/product_sources/amazon/image_urls.py | 采集与单图流程共用 |

应用层、测试和操作文档均使用正式包路径。旧兼容模块及未使用的 BAT 入口已删除。
