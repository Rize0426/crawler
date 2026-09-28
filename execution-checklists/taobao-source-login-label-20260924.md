# 淘宝源登录态与批次源标识执行看板

> 范围：仅核对 Docker/淘宝商品源、批次源标识及其定向测试。不得修改
> `image_prompt_template_亚马逊英文.txt`、`image_prompt_template_亚马逊中文.txt`、
> `image_prompt_template_淘宝.txt` 的中文提示词主体；不读取或记录账号、密码、Cookie 内容。

## 任务进度

- [x] 定位实际淘宝代码目录（`app/product_sources`）及 Docker/Compose 入口
- [x] 核对批次页源选择控件与语言到来源的现有路由
- [x] 确认基础 `taobao-auth` 与 worker 的登录态路径错配
- [x] 梳理人工获取淘宝登录态的完整步骤
- [x] 将批次控件显示文案改为“淘宝源 / 亚马逊源”（保留原值与路由）
- [x] 让持久 Profile 使用有头中文上下文并落实 Profile 互斥等待
- [x] 完成淘宝登录链路与采集审计的定向校验
- [x] 完成前端测试/类型检查与 Python 定向测试
- [x] 校验提示词主体哈希和本次差异范围
- [x] 评估 Selenium 重构、淘宝 H5/手机端及替代中国电商平台路线
- [x] 读取指定失败任务的 `collection_audits.json` 并核对浏览器阶段原始错误
- [x] 排查该次审计的登录态模式、Profile 锁及 Chromium/Xvfb 启动链路
- [x] 核对 `deploy/taobao-browser` 独立登录模块及当前 worker 是否加载该模块
- [x] 按用户决定暂不启用淘宝移动端/H5 计划
- [x] 按用户决定取消 Selenium 重构计划
- [x] 停止基础 worker，并通过淘宝 override 构建独立登录维护容器
- [x] 确认并清理无进程占用的 Chromium 历史 `Singleton*` 遗留链接
- [x] 验证 `taobao-login` 的 Xvfb、noVNC、Chromium 与 Profile 挂载均正常运行
- [x] 人工完成淘宝登录并确认搜索页能够正常显示商品
- [x] 优雅停止登录容器并使用淘宝 override 强制重建正式 worker
- [x] 将淘宝/亚马逊浏览器搜索收敛为 2 个关键词、每词 2 页，并增加单次最多 5 页硬限制
- [x] 将淘宝搜索与商详导航抖动默认值调整为 3000～7000 ms
- [x] 将淘宝/亚马逊商详补全、候选复核及参考候选池统一限制为前 10 个商品
- [x] 先按公开热度与文本相关性确定 Top10，再在 Top10 内以视觉相似度为主选择 Top1 商品
- [x] 修复视觉排序复用上一候选公开分及 Top1 切换污染候选审计 ID 的问题
- [x] 完成搜索预算、详情上限、Top10、Top1、中文紧凑计数与审计一致性回归测试
- [x] 单图流程改为 Top10 各取一张搜索缩略图，以公开排名 40% / 视觉相似度 60% 选择 Top1
- [x] 单图流程只对最终 Top1 发起一次详情补全，浏览器启动级失败不在同轮重试
- [x] 参考图下载严格限制为最终 Top1，不再遍历备用候选或跨商品拼图
- [x] 在不替换运行容器的情况下构建包含当前改动的新 worker 镜像
- [x] 当前任务结束后通过独立 noVNC 登录模块检查持久 Profile 页面状态
- [ ] 完成任务级提前停止与详情审计修正后，再替换并核对正式 worker

## 已确认证据

- 用户指定的 `app/product/_sources` 不存在；实际目录为 `app/product_sources`。
- 基础 Compose 的 worker 读取 `/data/taobao-auth/taobao-storage-state.json`，维护脚本默认写入 `/data/taobao-profile/storage-state.json`；已通过 Compose 环境变量将二者对齐。
- Docker override 使用同一 `taobao_profile` 外部卷；持久 Profile 必须避免 worker 与登录维护容器同时打开。
- `TAOBAO_PROFILE_LOCK_TIMEOUT_SECONDS` 原先只出现在 Compose，浏览器辅助层尚未读取。
- `zh-CN` 由现有路由映射到淘宝，`en` 映射到亚马逊；本次只改显示文案，不改变枚举值、模板路径或提示词主体。
- 批次控件已改为显示“淘宝源 / 亚马逊源”，提交值仍为 `zh-CN` / `en`。
- `taobao_browser_context` 现在对持久 Profile 强制 `headless=False`、`locale=zh-CN`，并按 `TAOBAO_PROFILE_LOCK_TIMEOUT_SECONDS` 进行跨进程锁等待。
- Profile 锁文件位于共享 Profile 目录内，保证 worker 与登录维护容器看到同一把锁。
- “淘宝搜索采集异常（异常页数：0）”不能单独证明浏览器初始化失败；必须同时核对 `attempted_page_count`、`blocked_page_count` 和 `issues.stage`。本次 `error_page_count=0` 是因为门禁页单独计入 `blocked_page_count`。
- Selenium 与现有 Playwright 都驱动 Chromium，不能改变账号、IP、设备环境和访问行为形成的服务端风控结论；不建议以解决验证码为目的重构。
- 淘宝 H5 可作为保留 Playwright 的功能开关 PoC，但不能预设反爬更弱，也不应逆向或绕过签名/验证码。
- 优先路线是平台授权 API、授权供应商数据、人工参考 URL 或合规数据服务；替代平台网页抓取仍需独立验证条款、字段完整性和门禁率。

## 指定失败审计（2026-09-24）

- 审计时间：`2026-09-24T19:12:32+08:00` 至 `2026-09-24T19:15:00+08:00`，状态为 `BLOCKED`。
- `authentication=persistent_profile`；预期 10 页，实际尝试 9 页，其中成功 8 页、门禁 1 页、异常 0 页。
- 成功页共解析 400 条，最终审计记录数为 199；这证明该次运行已成功创建浏览器、进入搜索页并执行解析。
- `issues` 中不存在 `stage=browser` 项，因此没有“登录态文件缺失”“Profile 锁超时”或“Chromium/Xvfb 启动失败”的原始错误。
- 唯一 issue 为 `stage=search`、`issue=captcha_or_login_page`；门禁页 HTTP 状态为 200，iframe 指向淘宝 `punish` 页面并包含 `action=captchadrag`，同时命中 `captcha`、`x5sec`、`secdev` 等标记。
- 结论：该次失败发生在第 9 次页面访问时，是淘宝搜索接口触发滑块风控，不是浏览器初始化或 Profile 锁故障。

## 当前容器核对（2026-09-28）

- `deploy/taobao-browser` 是独立的淘宝浏览器维护部署层：`taobao-login` 通过 noVNC 供人工登录，正式 `worker` 通过 Xvfb 采集，两者共享外部卷 `taobao_profile`，但不能同时打开该 Profile。
- 该部署层是基础 Compose 的 override，必须同时指定 `-f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml`；它不是仅靠目录存在就会自动加载的独立 Compose 项目。
- 当前 `crawler-worker-1` 使用基础 Compose：只读挂载宿主机 `storage/taobao-auth` 到 `/data/taobao-auth`，并设置 `TAOBAO_STORAGE_STATE=/data/taobao-auth/taobao-storage-state.json`。
- 当前容器的 `com.docker.compose.project.config_files` 仅为 `D:\cmy\crawler\docker-compose.yml`，启动命令也是普通 Dramatiq 命令；因此当前实例没有加载 `deploy/taobao-browser/docker-compose.taobao.yml`。
- 登录态文件在宿主机和 worker 内均存在且可读，大小为 1,786,181 字节，最后修改时间为 `2026-09-22T15:36:45+08:00`；未读取或记录文件内容。
- 当前 worker 没有挂载 `/data/taobao-profile`，因此它与上述使用 `persistent_profile` 的历史审计不是同一个启动配置，不能用当前挂载反推历史运行配置。
- Docker 卷 `taobao_profile` 存在，检查时没有残留 `.crawler-profile.lock`；指定审计也没有锁超时 issue。

## 独立登录模块运行记录（2026-09-28）

- 已停止原 `crawler-worker-1`，并使用根 Compose 与淘宝 override 构建、启动 `crawler-taobao-login-1`。
- 首次启动发现 Chromium 原生 `SingletonLock` 指向已不存在的旧容器 `66c87ac8185c`、进程 42；同时存在同时间的 `SingletonCookie` 与 `SingletonSocket`。
- 已确认没有运行中的容器占用 `taobao_profile`，三个条目均为 `2026-09-24` 遗留的 Linux 符号链接；仅清理这三个临时链接，未删除 Profile、Cookie 数据库或其他登录数据。
- 清理后登录容器已成功运行，`127.0.0.1:6080` 返回 noVNC 页面；Xvfb、Openbox、x11vnc、websockify、登录脚本和 Chromium 进程均存活。
- 用户已人工完成淘宝登录，并确认淘宝搜索页能够正常显示商品。
- 登录容器已按 60 秒宽限期优雅停止；`storage-state.json` 与 Chromium Cookie 数据库均在停止时更新，三个 `Singleton*` 临时链接已由 Chromium 自动清理。
- 正式 `crawler-worker-1` 已使用两个 Compose 文件强制重建；Compose 标签包含根文件与淘宝 override，启动命令为 `xvfb-run ... dramatiq`，并读写挂载 `taobao_profile:/data/taobao-profile`。
- Xvfb 与 Dramatiq 进程均存活，worker 日志显示 `Worker process is ready for action`；未发现 Profile、Chromium 或 Xvfb 启动错误。

## 本次校验记录

- `.venv/Scripts/python.exe -m pytest tests/test_product_sources.py tests/test_single_image_generation.py -q`：29 passed，2 subtests passed。
- `frontend npm test -- --run src/views/BatchListView.test.ts src/views/SingleImageGenerationView.test.ts`：2 files、7 tests passed。
- `frontend npm run type-check`：通过。
- 基础 Compose 与淘宝 override 的 `docker compose config --quiet`：通过。此前校验时 Docker daemon 未运行；本轮 daemon 已运行，并完成当前 worker 挂载、Compose 标签及登录态文件可读性的只读核对，未发起新的淘宝抓取。
- 登录模块校验时 SHA-256：亚马逊英文 `CF93FD590D949AECFD9C29CCAFC76ABB1797BE930356975B3983839EEA9BAFE4`；亚马逊中文 `924926FA80C10AAE87154EBE735B3E1C3FF92F46D539087726F2D2BBB5CD588C`；淘宝 `3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`。本任务当时未编辑三份模板。

## 爆品抓取优化校验（2026-09-28）

- `.venv/Scripts/python.exe -m unittest tests.test_single_image_generation -v`：21 项通过；覆盖单候选缩略图上限、40/60 Top1、单次详情、启动失败不重试及参考图仅来自 Top1。
- `.venv/Scripts/python.exe -m unittest tests.test_reference_service tests.test_reference_retry_limits -v`：6 项通过；共享参考服务与断点重试兼容性通过。
- `python -m compileall`：本轮涉及的商品源、单图、批次、参考图与采集器模块均通过语法编译。
- `docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet`：通过。
- 聚焦回归：`79 passed, 1 deselected, 2 subtests passed`；覆盖总页数上限 5、详情上限 10、3～7 秒默认抖动、Top10 截断、视觉 Top1 切换、失败详情不在同轮重试、中文 `万/千` 计数及候选审计。
- 完整聚焦文件运行结果为 `79 passed, 1 failed, 2 subtests passed`；唯一失败是亚马逊英文提示词模板当前 SHA-256 与既有固定哈希断言不一致。按任务约束未修改或回退任何提示词主体，也未把当前差异写入固定哈希测试。
- 本轮复核时三份模板 SHA-256 分别为：亚马逊英文 `9BFC197C3915E844D4D43092F718028B20B93E76C8CD011BF5A27E0718AC0435`、亚马逊中文 `D5E1F7B73F3058E6400E4170A1BEA8540B5332CE50394EFEDAA452738FDC934B`、淘宝 `3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`；本轮优化未编辑三份模板。
- 重建前只读核对发现一条单图任务仍为 `collecting`，且更新时间持续推进；为避免中断用户任务，本轮 worker 重建必须等待该任务退出活动状态。
- 该单图任务随后以 `TAOBAO_ACCESS_BLOCKED` 结束；Profile 的 `Default/Cookies` 在同一时间写回，证明正式 worker 实际使用了共享持久 Profile。
- 停止 worker 后启动 `taobao-login`，noVNC、Xvfb、Chromium 与共享 `taobao_profile` 均正常；页面显示淘宝图片验证门禁，而不是普通未登录页。该结果说明当前阻断来自淘宝搜索访问风控，不能仅靠重新生成或重新挂载登录态解决。
- 当前新镜像已构建但尚未替换正式 worker；noVNC 维护容器仍独占 Profile，等待人工处理验证或明确结束维护窗口。

## 待运行环境确认

- 当前基础 Compose 的登录态快照虽然存在且已挂载，但是否仍有效不能由文件存在性判断；如继续使用该模式，需要在低频重试前人工确认登录状态。
- 指定审计已确认真实页面触发 `captchadrag` 风控；在无法完成人工验证时应停止自动重试，避免继续提高账号/IP 风险等级。
- 后续重新维护登录态时，必须先停止正式 worker，再启动 `taobao-login`；维护完成后继续使用两个 Compose 文件启动 worker。
