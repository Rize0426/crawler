# 淘宝 Linux 持久化浏览器

该部署层只修改淘宝 worker 的浏览器环境。基础 `docker-compose.yml` 和 Amazon
采集路径保持不变。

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
   ssh -L 6080:127.0.0.1:6080 user@server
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
