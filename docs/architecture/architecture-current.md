# 当前架构基线

## 稳定入口

- Amazon 浏览器采集：python -m app.product_sources.amazon。
- 规则中心：python -m app.rule_center。
- Web API：app.api.main:app。
- Worker：app.worker.actors，actor 注册入口保持不变。
- 单图流程：python -m app.single_image_generation.cli。

## 模块边界

- app/rule_center：规则抓取、SQLite 版本库和差异巡检，与商品 PostgreSQL 数据库隔离。
- app/pipeline：Web worker 与单图流程共用的商品阶段、上下文、检索/排序能力；不提供独立命令行入口。
- app/product_sources：Amazon/淘宝采集契约、路由和适配器。
- app/vision、app/generation：批次与单图共用的视觉和生成能力。
- app/api：main.py 直接组合批次创建、批次列表、商品、导入、工作流、产物和单图任务 router；route_support.py 提供共享依赖与辅助逻辑。routes.py 仅作兼容聚合 facade；app/worker 保持稳定任务注册入口。

## 不变约束

- 不修改数据库表、Alembic 历史、API URL、actor 名称、队列、资源路径和 Compose 挂载。
- 所有 Python 命令从 app 包启动，不保留根目录兼容脚本。
- storage 和 output 保持现有运行路径，仅从源码跟踪范围中排除生成物。
