# 淘宝 Linux 持久化浏览器

该部署层只修改淘宝 worker 的浏览器环境。基础 `docker-compose.yml` 和 Amazon
采集路径保持不变。

## 基础 compose：导出 storage-state

如果只需要导出登录态 JSON、暂不使用 Linux 持久化 Profile，可直接使用基础 compose
中的 `taobao-auth` 维护容器。该服务已将登录 Profile 和导出文件分别挂载到宿主机的
`storage/taobao-login-profile` 与 `storage/taobao-auth`；worker 会从同一登录态目录只读加载
`/data/taobao-auth/taobao-storage-state.json`。

1. 启动维护容器：

   ```powershell
   docker compose --profile maintenance up --build taobao-auth
   ```

2. 在浏览器打开 `http://127.0.0.1:6080/vnc.html?autoconnect=true`，完成淘宝扫码/人工登录，
   并确认搜索页可以正常显示商品。
3. 用 `Ctrl+C` 或 `docker compose --profile maintenance stop taobao-auth` **优雅停止**维护容器，
   等待 Chromium 关闭并写出 `storage/taobao-auth/taobao-storage-state.json`。
4. 启动基础 worker：

   ```powershell
   docker compose up -d --build worker
   ```

   不要把登录态 JSON 提交到 Git；重新登录前先停止 worker，避免 Profile 被并发打开。

需要长期复用同一 Linux Chromium Profile、或通过 Xvfb 运行正式淘宝 worker 时，使用下面的
`taobao_profile` 外部卷方案。

## 首次初始化

1. 创建不会被 `docker compose down -v` 删除的外部卷：

   ```powershell
   docker volume create taobao_profile
   ```

2. 暂停正式 worker，避免它与登录容器同时打开 Profile：

   ```powershell
   docker compose stop worker
   ```

3. 启动维护桌面：

   ```powershell
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance up --build taobao-login
   ```

4. 远程服务器只通过 SSH 隧道访问 noVNC：

   ```text
   ssh -L 6080:127.0.0.1:6080 root@192.168.0.221
   http://127.0.0.1:6080/vnc.html?autoconnect=true
   ```

5. 扫码并确认淘宝搜索页可见后停止维护容器，让 Chromium 正常关闭并写回卷。

## 正式运行

始终带上淘宝 override 启动 worker：

```powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml up -d --build worker
```

同一个 `taobao_profile` 任一时刻只允许一个 Chromium 打开。需要重新登录时先停止
worker，再启动 `taobao-login`。不要直接编辑 Docker 卷目录或删除 Chromium 的
`SingletonLock`；升级 Playwright/Chromium 前应在浏览器停止状态下冷备该卷。

noVNC 只负责人工登录与维护，不会绕过验证码或账号/IP 风控。正式采集仍会把门禁
记录为 `BLOCKED`，不会将其归类为正常零结果。

## 方案四保护参数

截图中的 `deploy/taobao-browser` 是部署配置目录，真正的 Chromium Profile 保存在外部卷
`taobao_profile`，容器路径为 `/data/taobao-profile`。默认卷名可通过
`TAOBAO_PROFILE_VOLUME` 调整，不要直接编辑 Docker Desktop 的卷物理目录。

淘宝 override 默认启用以下保护：

- worker 使用单线程，搜索与详情串行复用同一个 Profile 锁。
- 每次页面完成后等待 5～12 秒再导航；该间隔会随 Profile 持久化并跨任务生效，页面出现
  `x5sec` 弱风险标记时自动扩大等待。
- 每个关键词默认只访问第一页。`TAOBAO_PAGE_OFFSET_SIZE=0` 表示深页关闭，避免当前已观测到的
  “逻辑第 2 页、实际仍为第 1 页”重复请求。只有完成独立验证后，才能同时提高
  `TAOBAO_MAX_PAGES_PER_QUERY` 并设置正确的分页偏移。
- 搜索与详情共用一小时滚动请求预算，默认最多 10 次导航；预算耗尽后冷却 30 分钟。
- 命中验证码、`punish` 或 HTTP 403/429 后，首次冷却 1 小时；连续命中时指数增加，
  最长 6 小时。状态保存在 `/data/taobao-profile/.crawler-risk-state.json`。
- 深页最终 URL 未变化或商品 ID 高度重复时立即停止，不把重复第一页继续计入候选。
- 风控状态无法可靠读写时失败关闭；共享状态文件只允许与持久 Profile 文件锁一起使用。

不要通过删除 `.crawler-risk-state.json` 规避冷却。需要人工维护登录态时，先停止 worker，
再启动 `taobao-login`；确认账号能正常浏览后仍应等待冷却时间结束。
