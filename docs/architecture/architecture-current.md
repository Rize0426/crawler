# 当前架构基线

## 稳定入口

- 商品流水线：python -m app.pipeline。
- Amazon 浏览器采集：python -m app.product_sources.amazon。
- 规则中心：python -m app.rule_center。
- Web API：app.api.main:app。
- Worker：app.worker.actors，actor 注册入口保持不变。
- 单图流程：python -m app.single_image_generation.cli。

## 模块边界

- app/rule_center：规则抓取、SQLite 版本库和差异巡检，与商品 PostgreSQL 数据库隔离。
- app/pipeline：商品流程上下文、阶段与公共检索/排序编排。
- app/product_sources：Amazon/淘宝采集契约、路由和适配器。
- app/vision、app/generation：批次与单图共用的视觉和生成能力。
- app/api、app/worker：稳定 HTTP 和任务注册入口。

## 不变约束

- 不修改数据库表、Alembic 历史、API URL、actor 名称、队列、资源路径和 Compose 挂载。
- 所有 Python 命令从 app 包启动，不保留根目录兼容脚本。
- storage 和 output 保持现有运行路径，仅从源码跟踪范围中排除生成物。
