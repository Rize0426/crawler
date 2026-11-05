# 项目文档与建设历程

这里保留项目的需求、设计、执行计划、排障记录、验证结果和参考素材，用于回顾当时为什么做出某项决定，以及它如何演进为现在的实现。

自 2026-11-05 起，整个 `docs/` 与根目录的 `execution-checklists/` 纳入 Git。此前只有 `architecture/`、`development/` 和 `operations/` 三个文档子目录被放行。本次归档保存现有文件的快照，无法补回这些文件进入 Git 之前的逐次编辑记录。

## 阅读入口

- [商品工作台使用指南](operations/user-guide.md)：批次与单图任务、商品导入、批量修改、定价、草稿保存和小红书导出。
- [项目建设历程](development/project-history.md)：依据 Git 提交整理的阶段节点与回顾命令。
- [版本管理范围与忽略规则](development/version-control.md)：说明哪些内容归档、哪些内容保留在运行环境。
- [当前架构基线](architecture/architecture-current.md)与[迁移映射](architecture/migration-map.md)：查看架构整理时的模块边界。
- [迁移前基线](development/baseline-results.md)与[迁移验证结果](development/migration-results.md)：查看当时的验证证据。
- [执行与排障检查单](../execution-checklists/)：查看具体任务的调查、约束和验收记录。

## 文档分布

| 路径 | 内容 |
| --- | --- |
| `architecture/` | 架构基线、模块边界和迁移映射 |
| `development/` | 开发验证、项目历程与版本管理约定 |
| `operations/` | 运维与规则中心运行说明 |
| `md/legacy-executed/` | 早期项目计划、网页化设计、工作台实施方案及交接记录 |
| `md/pending/` | 待办方案和技术选型记录，是否已实施需对照后续提交确认 |
| `md/execution-checklists/` | 与历史方案配套的执行检查 |
| `issue-summaries/` | 历史故障、缺失字段及优化记录，包含原始 Word 文档 |
| `generated-images-from-reference-sample-prompts/` | 生图参考样例图片 |
| `image-urls-oss/`、`txt/` | OSS 准备事项和早期零散备忘 |
| 根目录的计划与流程文档 | 发布流程、图文主图模板、统一生图、Amazon 单图链路和界面调整记录 |

历史计划和“当前架构”等文件反映各自编写时的结论，不能仅凭文件名判断它们仍符合最新代码。`legacy-executed` 和 `pending` 也是既有归档分类，不作为今天的完成状态证明。

部分界面文档引用 `.review-artifacts/` 中的本地验收截图；该目录继续忽略，因此相关截图不会随这次文档归档上传。文档内保留的内网地址属于历史环境说明，不能视为新环境的可用入口。

## 后续记录方式

1. 每次重要改动在文档中写明日期、问题、决定、实现结果、验证和未完成事项，并随对应代码提交。
2. 新建排障记录时优先使用 Markdown，便于查看逐行差异；原始 Word、TXT 和图片仍可作为附件保留。
3. 计划发生变化时保留原方案，追加实际结果与后续记录的链接；避免把设想改写成已经完成的事实。
4. 文档中使用配置变量名、脱敏样例和必要的错误摘要；真实密钥、Cookie、登录状态与原始商品运行数据留在受控环境。
