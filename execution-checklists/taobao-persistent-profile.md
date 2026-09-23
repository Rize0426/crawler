# 淘宝持久化 Profile 与门禁状态优化看板

> 范围：仅检查淘宝 Playwright 采集、单图候选状态传播、相关测试及任务 `7af39427-25a6-48f4-bb55-85e2861bd344` 的运行审计；不修改 `image_prompt_template` 与 `image_prompt_template_Chinese` 的中文提示词主体。

## 任务进度

- [x] 锁定相关目录、现有登录初始化脚本和门禁探针位置
- [x] 核验现有审计结论并确认失败阶段为淘宝门禁、非候选复核
- [x] 评估独立持久化 Profile 方案与当前运行环境的适配性
- [x] 完成 Docker Linux Named Volume + Xvfb/noVNC 方案的可行性评估
- [ ] 等待确认是否按 Docker Linux 方案实施
- [ ] 将持久化 Profile、严格门禁状态和串行节奏接入正式任务
- [ ] 隔离 `BLOCKED` 与正常零结果的业务统计和用户提示
- [ ] 增加中文注释及定向回归测试
- [ ] 执行相关测试、模板主体未变校验和差异检查

## 证据记录

- 2026-09-22：现有 `scripts/taobao_login.py` 已用独立 Profile 启动人工登录，但正式采集的 `_new_taobao_context` 当前仅可选读取 `TAOBAO_STORAGE_STATE`，尚未确认复用该 Profile。
- 2026-09-22：现有采集器已识别 `action=captcha`、`_____tmd_____`、`x5sec`、`secdev`、`punish` 并记录逐页 `parsed_count`，但状态命名和上层传播仍需核查。
- 2026-09-22：上层工作流只判断候选列表是否为空，没有读取门禁审计状态，因此会把 `access_gate + parsed_count=0` 错报为“未找到同类商品”。
- 2026-09-22：Docker worker 只读挂载导出的 storage state，未挂载 Profile；Windows Chrome Profile 不能无依据直接复用于 Linux Chromium，实施前必须确认正式运行位置。
- 2026-09-22：Docker 内原生初始化是当前架构下更可靠的 Profile 方案；初始化与正式采集必须使用同一镜像、同一浏览器版本和同一 Linux Profile。
- 2026-09-22：noVNC 仅承担人工扫码与状态维护；正式 worker 需通过 Xvfb 以 `headless=False` 运行，并独占可写 Profile。当前默认双线程会产生 Profile 锁冲突，实施时必须串行化淘宝浏览器访问。
- 2026-09-22：Xvfb/有头模式只能减少明显的无头环境差异，不能保证解除账号、IP、设备信誉或行为风控；无论是否改善召回，`BLOCKED` 与正常零结果仍必须在业务状态层隔离。

- [x] 代码与 Compose 静态核验：确认基础 worker 使用 storage-state，Profile/noVNC 仅在 override 且需显式 profile 启动。
- [x] 运行环境核验尝试：Docker Engine named pipe 权限拒绝，未能读取实际容器挂载、卷和 noVNC 状态。
- [ ] 待用户执行命令回传：确认 taobao_profile 卷、worker 环境变量/挂载及 taobao-login noVNC 状态。
