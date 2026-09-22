# 淘宝持久化 Profile 与门禁状态优化看板

> 范围：仅检查淘宝 Playwright 采集、单图候选状态传播、相关测试及任务 `7af39427-25a6-48f4-bb55-85e2861bd344` 的运行审计；不修改 `image_prompt_template` 与 `image_prompt_template_Chinese` 的中文提示词主体。

## 任务进度

- [x] 锁定相关目录、现有登录初始化脚本和门禁探针位置
- [ ] 核验指定中文任务日志并确认失败阶段
- [ ] 评估独立持久化 Profile 方案与当前运行环境的适配性
- [ ] 将持久化 Profile、严格门禁状态和串行节奏接入正式任务
- [ ] 隔离 `BLOCKED` 与正常零结果的业务统计和用户提示
- [ ] 增加中文注释及定向回归测试
- [ ] 执行相关测试、模板主体未变校验和差异检查

## 证据记录

- 2026-09-22：现有 `scripts/taobao_login.py` 已用独立 Profile 启动人工登录，但正式采集的 `_new_taobao_context` 当前仅可选读取 `TAOBAO_STORAGE_STATE`，尚未确认复用该 Profile。
- 2026-09-22：现有采集器已识别 `action=captcha`、`_____tmd_____`、`x5sec`、`secdev`、`punish` 并记录逐页 `parsed_count`，但状态命名和上层传播仍需核查。
