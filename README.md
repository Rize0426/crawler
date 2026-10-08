# 商品研究、淘宝采集、文案生图与网页工作台

项目正式入口是 `run_pipeline.py`。流程全程无 `input()` 或人工确认：

```text
初始样例
-> 内网 Elasticsearch 检索
-> 严格相关商品不足时使用本机 Playwright 搜索 Amazon
-> 抓取候选详情
-> 当前公开信号 Top 10
-> 生成 4 张详情营销图
-> GPT 优化 Listing
-> 图片上传阿里云 OSS
-> 按字段映射填写 Excel
-> 输出审计与阻塞报告
```

`mvp_pipeline.py` 仅是旧命令和旧导入的兼容入口。共享实现已经拆入 `app/`，新功能不得继续写入兼容文件。

## 淘宝登录态、完整构建与虚拟机部署（必读）

本节是淘宝采集在 Linux 虚拟机上的标准操作手册。目标机器固定为
`root@192.168.0.221`，项目目录固定为 `/opt/crawler`。所有生产命令都必须同时指定根
Compose 文件和淘宝 override 文件：

```bash
cd /opt/crawler
```

下面的生产命令都完整写出两个 `-f` 参数，避免误用基础 Compose 导致 worker 回到
`storage-state` JSON 模式。

### 认证模式先选清楚

项目有两种互斥的淘宝认证方式：

| 模式 | 登录态存放位置 | 正式 worker 启动方式 | 适用场景 |
| --- | --- | --- | --- |
| Linux 持久化 Profile（VM 推荐） | 外部 Docker 卷 `taobao_profile`，容器内为 `/data/taobao-profile` | 必须使用淘宝 override | VM 生产采集、长期复用同一个 Linux Chromium |
| `storage-state` JSON（备用） | `storage/taobao-auth/taobao-storage-state.json` | 只使用基础 `docker-compose.yml` | 本机临时调试或不需要持久 Profile 的场景 |

VM 不要把两种模式混用。淘宝 override 会显式清空 `TAOBAO_STORAGE_STATE`，worker 以
`taobao_profile` 中的 Chromium Cookie/Profile 为准；此时“保存登录态”指让 Chromium
优雅退出并把 Profile 写回外部卷，不是把 JSON 复制到 Git。登录维护容器
`taobao-login` 与正式 `worker` 任一时刻只能有一个打开该卷。
不要把 Windows 本机的 Chrome 全量 Profile 目录直接复制到 Linux VM；在 VM 的外部卷中
通过 noVNC 完成登录，避免 Chromium 版本、锁文件和文件权限不兼容。

### 发布前本地检查（Windows）

在把代码推送到 VM 前，先在开发机完成后端、前端和 Compose 配置检查。首次安装才执行
`install.bat`；日常更新只需使用已有 `.venv`，避免每次清空虚拟环境：

```powershell
Set-Location D:\cmy\crawler
if (!(Test-Path .\.venv\Scripts\python.exe)) { .\install.bat }
if (!(Test-Path .\frontend\node_modules)) {
    Push-Location .\frontend
    npm ci
    Pop-Location
}

.\.venv\Scripts\python.exe -m unittest discover -s tests -v
Push-Location .\frontend
npm run lint
npm run type-check
npm run test
npm run build
Pop-Location

docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
git diff --check
```

确认测试通过后，只提交本次审核过的代码文件并推送到部署分支；不要使用 `git add -A` 把
`.env`、登录态、运行日志或 `storage/` 带入提交：

```powershell
git status --short
git add README.md  # 按实际发布内容替换为本次确认过的文件
git commit -m "更新淘宝采集与部署流程"
git push origin main
```

VM 上的 `git pull --ff-only origin main` 只会拉取已推送的提交；未推送的本地改动不会自动
出现在生产环境。

`frontend/Dockerfile` 会在镜像构建时重新执行 `npm ci` 和 `npm run build`；后端镜像会安装
Python 依赖、Playwright Chromium 和 RAR 解包工具。因此 VM 上的“完整构建”必须使用下面
的两个 Compose 文件执行 `up -d --build`，不能只运行前端 `npm run build`。

### Windows 本机 Docker 部署（含淘宝登录）

本流程在 Windows PowerShell 中运行，使用 Docker Desktop 和 Compose v2。它使用 Linux
容器中的 Chromium 持久 Profile，并将其保存在 Docker 外部卷 `taobao_profile`；不要与
下面的 `storage-state` JSON 备用模式混用。首次运行前安装并启动 Docker Desktop，然后执行：

```powershell
Set-Location D:\cmy\crawler
docker version
docker compose version

# 只在没有本机 .env 时从模板创建；已有配置不会被覆盖。
if (!(Test-Path .\.env)) { Copy-Item .\.env.example .\.env }
notepad .\.env
```

首次部署时，在记事本中至少把 `POSTGRES_PASSWORD=replace-me` 改成强密码；按需填写
AIHUB、Amazon ES 和 OSS 配置并保存。数据库卷创建后再改数据库密码不会自动更新已有
PostgreSQL 用户密码。不要提交 `.env` 或真实凭证。默认 `TAOBAO_PROFILE_VOLUME` 为
`taobao_profile`；如果在 `.env` 中改了卷名，后续 `docker volume create` 也必须使用相同
名称。

先建立登录态卷并校验 Compose 合并配置，然后启动人工登录桌面。维护容器和 worker 不能
同时打开这个 Profile；`stop worker` 在首次部署时没有运行中的 worker 也可以执行：

```powershell
docker volume create taobao_profile
docker volume inspect taobao_profile

docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance up -d --build taobao-login
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance ps
```

在本机浏览器打开 <http://127.0.0.1:6080/vnc.html?autoconnect=true>，在 Chromium 中人工
扫码或登录淘宝，并确认搜索页和商品详情页可以正常打开。此为本机部署，不需要 SSH 隧道；
noVNC 端口只绑定到 `127.0.0.1`。登录完成后回到 PowerShell，优雅停止维护容器，让
Chromium 将 Profile 写回卷，再构建并启动完整服务：

```powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance stop -t 60 taobao-login
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance logs --tail=50 taobao-login

docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production up -d --build
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps
Invoke-RestMethod http://127.0.0.1:8000/health
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1/).StatusCode
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production logs --tail=100 api worker frontend reverse-proxy
```

健康检查应返回 `status: ok`，首页状态码应为 `200`。正式入口是
<http://127.0.0.1/>；前端开发端口为 5173，API 为 8000。需要重新登录时，先停止正式 worker，
再按上面的 `taobao-maintenance up`、浏览器登录、`taobao-maintenance stop` 顺序操作，最后
重新执行带 `--profile production` 的 `up -d --build`。不再使用服务时可执行：

```powershell
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production down
```

普通 `down` 会保留数据库、任务文件和淘宝登录态卷；禁止使用 `down -v` 或 `docker volume rm`
删除这些数据。基础 Compose 会将数据库、Redis、API 和前端端口发布到宿主网络接口，本机使用
时仍应检查 Windows 防火墙，不要将这些端口暴露到不可信网络。淘宝验证码、403/429 或风控
门禁应停止采集并等待冷却；noVNC 只用于人工登录，不绕过验证。

#### 本机代码更新后的重新部署

应用代码会复制进 Docker 镜像，因此代码更新后只执行 `docker compose restart` 不会加载新
代码，必须重新构建镜像。`.env`、数据库、任务文件和 `taobao_profile` 卷不需要重新创建，
登录仍有效时也不需要再次扫码。如果代码来自远程仓库，先确认没有需要保留的本机未提交改动，
再执行以下可选的同步命令；代码已经在当前工作区更新时跳过这三行：

```powershell
Set-Location D:\cmy\crawler
git status --short
git fetch origin
git pull --ff-only origin main
```

完整重新部署按下面顺序执行。先构建新镜像可以让旧服务在构建期间继续运行；切换前再优雅停止
worker，确保它释放并写回淘宝 Profile：

```powershell
Set-Location D:\cmy\crawler

docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet

# 确保人工登录容器没有占用 Profile；未启动时执行此命令也不会删除登录态。
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile taobao-maintenance stop -t 60 taobao-login

# 构建包含当前后端、worker 和前端代码的新镜像。
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production build

# 让旧 worker 优雅退出，再使用新镜像重建服务并等待健康检查。
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production up -d --remove-orphans --wait --wait-timeout 180

docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps
Invoke-RestMethod http://127.0.0.1:8000/health
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1/).StatusCode
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production logs --tail=100 api worker frontend reverse-proxy
```

API 容器启动时会自动执行数据库迁移。健康检查应返回 `status: ok`，首页状态码应为 `200`。
如果登录已经失效或出现登录门禁，再按上一节的顺序停止 worker、启动 `taobao-login`、通过
noVNC 人工登录、优雅停止 `taobao-login`，然后重新执行本节的 `up` 和验收命令。普通代码
更新不要删除或重建 `taobao_profile` 卷。

#### 本机 502 Bad Gateway 快速恢复

如果生产入口 <http://127.0.0.1/> 返回 `502 Bad Gateway`，先重启前端并等待其健康，再重启
外层反向代理，使 Nginx 重新解析前端容器地址：

```powershell
Set-Location D:\cmy\crawler
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production restart frontend
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production up -d --wait --wait-timeout 120 frontend
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production restart reverse-proxy
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production ps frontend reverse-proxy
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1/).StatusCode
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml --profile production logs --tail=100 frontend reverse-proxy
```

基础开发模式没有 `reverse-proxy` 服务，访问 5173 端口出现 Bad Gateway 时执行：

```powershell
Set-Location D:\cmy\crawler
docker compose restart frontend
docker compose up -d --wait --wait-timeout 120 frontend
(Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5173/).StatusCode
docker compose logs --tail=100 frontend
```

页面应恢复为状态码 `200`。如果只有 `/api/` 返回 502，先检查
`http://127.0.0.1:8000/health` 和 `api` 日志；API 未健康时应修复或重启 `api`，单独重启前端
不能修复后端故障。此排障不需要重启 worker，也不会影响淘宝 Profile。

### VM 首次部署

以下步骤在目标 VM 上执行。首次部署前确认 Docker Engine、Docker Compose v2、Git 和可用的
外网/镜像源已经安装；不要把数据库、Redis 或淘宝 Profile 放在临时容器层。

1. 登录并检查代码目录。目录不存在时先检出仓库；已有目录不要重复 clone：

   ```bash
   # 在本机执行并进入 VM
   ssh root@192.168.0.221
   # 以下命令在登录后的 VM shell 执行
   # 仅首次、且 /opt/crawler 尚不存在时执行：
   test -d /opt/crawler/.git || git clone https://github.com/Rize0426/crawler.git /opt/crawler
   cd /opt/crawler
   git status --short
   git fetch origin
   git pull --ff-only origin main
   ```

   `git status --short` 有未提交改动时先备份并处理，不能用 `git reset --hard` 覆盖 VM 上的
   文件。`.env` 被 `.gitignore` 排除，代码更新不会覆盖它。

2. 初始化环境文件并填写真实配置。只在第一次执行复制命令，之后保留 VM 上已有的 `.env`：

   ```bash
   test -f .env || cp .env.example .env
   chmod 600 .env
   vi .env
   ```

   至少检查 `POSTGRES_PASSWORD`、`APP_ENV=production`、`CORS_ORIGINS`、AIHUB、
   `AMAZON_ES_URL`、OSS 和淘宝参数。不要把密码、API Key、Cookie 或 `storage-state` 写入
   README、日志或 Git。若修改了 `TAOBAO_PROFILE_VOLUME`，后面的 Docker 卷名必须完全一致。

3. 创建持久化淘宝 Profile 外部卷（只需首次执行）：

   ```bash
   docker volume create taobao_profile
   # 如果 .env 中设置了 TAOBAO_PROFILE_VOLUME，必须把上面的名字替换成该值。
   docker volume inspect taobao_profile
   ```

4. 校验合并后的 Compose 配置，并先构建一次维护镜像：

   ```bash
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml config --quiet
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile taobao-maintenance build --pull taobao-login
   ```

5. 保存淘宝登录态。先确保没有正在运行的淘宝 worker，再启动维护桌面：

   ```bash
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile taobao-maintenance up -d --build taobao-login
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile taobao-maintenance ps
   ```

   在本机另开一个 PowerShell 建立 SSH 隧道，并保持该窗口运行（不要把 6080 直接暴露到
   公网）：

   ```powershell
   ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:6080:127.0.0.1:6080 root@192.168.0.221
   ```

   再开一个本机 PowerShell，用命令打开 noVNC：

   ```powershell
   Start-Process 'http://127.0.0.1:6080/vnc.html?autoconnect=true'
   ```

   在 noVNC 中人工扫码或
   登录，确认淘宝搜索页和商品详情页可以正常打开。脚本不接收密码或 Cookie 文本，也不绕过
   验证码、风控或 IP 门禁。若本机 6080 已占用，可将隧道左侧改为 6081，并访问
   `http://127.0.0.1:6081/vnc.html?autoconnect=true`。

   登录完成后必须优雅停止维护容器，等待 Chromium 写盘：

   ```bash
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile taobao-maintenance stop -t 60 taobao-login
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile taobao-maintenance logs --tail=50 taobao-login
   ```

   日志中应能看到登录态/Profile 已写入的提示；不要打印或复制 JSON 内容。若镜像源暂时
   不可达，先去掉 `build --pull` 中的 `--pull` 使用已缓存的基础镜像，网络恢复后仍要
   完成一次正常的全量构建和验收。

6. 构建并启动完整生产栈。`--profile production` 会额外启动 Nginx 反向代理（80 端口）；
   API 容器启动时会自动执行 `alembic upgrade head`：

   ```bash
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile production up -d --build
   ```

7. 验收服务和登录态：

   ```bash
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile production ps
   curl -fsS http://127.0.0.1:8000/health
   curl -fsS http://127.0.0.1/
   docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
     --profile production logs --tail=100 api worker frontend reverse-proxy
   ```

   `/health` 应返回 `{"status":"ok"}`，首页应返回 HTTP 200。对外使用
   `http://192.168.0.221/`；未启用 production profile 时，前端和 API 分别是 5173 和
   8000。数据库 5432、Redis 6379、API 8000 和 noVNC 6080 不应直接开放到公网，应由防火墙
   限制为内网或仅本机访问。

### 每次代码更新的固定 SOP

代码更新后按下面顺序执行。即使当前 Cookie 看起来仍然有效，也建议按流程打开维护容器并
优雅停止一次；如果只是镜像重建且会话仍有效，扫码步骤可以改为确认页面后直接退出。

```bash
# 在本机执行并进入 VM；以下命令均在 VM shell 执行
ssh root@192.168.0.221
cd /opt/crawler

# 1. 检查运行状态和未提交改动；不要覆盖 VM 私有配置
git status --short
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml ps

# 2. 拉取已经在本地测试并推送的代码
git fetch origin
git pull --ff-only origin main

# 3. 登录维护前先停止 worker，避免两个 Chromium 同时写同一个 Profile
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml stop -t 60 worker

# 4. 用新代码构建维护镜像并启动 noVNC
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile taobao-maintenance up -d --build taobao-login
```

保持原来的 VM SSH 窗口不动，在本机另开第二个 PowerShell，建立 SSH 隧道并保持该命令
运行：

```powershell
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:6080:127.0.0.1:6080 root@192.168.0.221
```

再开第三个本机 PowerShell，打开 noVNC：

```powershell
Start-Process 'http://127.0.0.1:6080/vnc.html?autoconnect=true'
```

在 noVNC 的 Chromium 中确认淘宝搜索页和商品详情页仍能打开；登录失效时人工扫码或重新
登录。确认完成后回到第一个 PowerShell 中仍保持连接的 VM shell，执行以下完整命令：

```bash
cd /opt/crawler

# 5. 让 Chromium 完整退出并写回 taobao_profile
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile taobao-maintenance stop -t 60 taobao-login
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile taobao-maintenance logs --tail=50 taobao-login

# 6. 重新构建并重建完整生产栈；不要使用旧的单文件 Compose 命令
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile production up -d --build

# 7. 验收迁移、容器和 HTTP
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile production ps
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1/
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile production logs --tail=150 api worker
```

维护容器停止后 noVNC 页面会断开，这是正常现象。验收完成后回到运行 SSH 隧道的第二个
PowerShell，按 `Ctrl+C` 关闭隧道；不要在 `taobao-login` 仍运行时直接关闭或强制删除容器。

#### VM 502 Bad Gateway 快速恢复

如果 VM 的 <http://192.168.0.221/> 返回 `502 Bad Gateway`，在 VM SSH shell 中执行下面的
完整命令。先等待前端健康，再重启反向代理，避免它继续使用前端容器的旧地址：

```bash
cd /opt/crawler
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \--profile production restart frontend
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \--profile production up -d --wait --wait-timeout 120 frontend
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \--profile production restart reverse-proxy
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \--profile production ps frontend reverse-proxy
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1/
docker compose -f docker-compose.yml -f deploy/taobao-browser/docker-compose.taobao.yml \
  --profile production logs --tail=100 frontend reverse-proxy
```

状态码应恢复为 `200`。如果只有 `/api/` 返回 502，先执行
`curl -fsS http://127.0.0.1:8000/health` 并检查 `api` 日志；API 未健康时应修复或重启 `api`，
而不是反复重启前端。不要为处理 Bad Gateway 重启 worker 或删除任何数据卷。

更新镜像或执行普通 `up --build` 不会删除 `taobao_profile`；真正会丢失登录态和业务数据的
操作是 `docker compose down -v`、`docker volume rm` 或手动删除卷内容。生产环境禁止执行这些
命令。PostgreSQL、Redis、`task_storage` 和 `taobao_profile` 都是持久数据，发布前应按
[`scripts/ops_backup.ps1`](scripts/ops_backup.ps1) 的原则完成数据库和文件卷备份；Linux VM
可使用等价的 `pg_dump` 与卷归档方案。构建失败时先保留旧容器和卷，修复代码后重新构建，
不要为了“清理”而删卷。

### `storage-state` JSON 备用流程（本机/临时调试）

该流程与 VM 推荐的持久 Profile 互斥。不要给同一个正式 worker 同时配置
`TAOBAO_PROFILE_DIR` 和 `TAOBAO_STORAGE_STATE`。

Windows 本机可以直接人工登录并导出 JSON：

```powershell
Set-Location D:\cmy\crawler
.\.venv\Scripts\python.exe .\scripts\taobao_login.py `
  --profile-dir .\storage\taobao-login-profile `
  --state-file .\storage\taobao-auth\taobao-storage-state.json
```

在打开的浏览器中完成登录，回到终端按 Enter。确认文件存在且非空后，基础 Compose 的
`worker` 会以只读方式加载它：

```powershell
Test-Path .\storage\taobao-auth\taobao-storage-state.json
docker compose --profile maintenance up -d --build taobao-auth
docker compose up -d --build worker
```

服务器上也可以用基础 compose 的 `taobao-auth` + SSH 隧道导出同一个 JSON，但该路径不应
替代 VM 的 `taobao_profile` 方案，也不要把 JSON 提交或复制到公开位置。更完整的 noVNC、卷
锁和风控参数说明见 [`deploy/taobao-browser/README.md`](deploy/taobao-browser/README.md)。

### 登录失效、风控和回滚边界

- 淘宝出现验证码、`punish`、403/429 或连续空结果时，按 `BLOCKED` 处理，停止 worker 并
  等待项目配置的冷却时间；不要删除 `.crawler-risk-state.json` 来绕过门禁。
- 维护容器和 worker 不能并发运行；不要手动删除 `SingletonLock`，也不要直接修改 Docker
  卷的物理目录。
- 回滚代码时先停止 worker，切换到已验证的提交并按“保存登录态 -> 构建 -> 验收”流程重新
  部署；保留原有 `.env` 和外部卷。不要用强制 reset 覆盖生产数据。
- noVNC 只用于人工维护登录态，不实现验证码绕过；账号、Cookie、API Key 和数据库密码
  只能通过 VM 的受限文件或 SSH 传输。

## 项目结构

```text
app/
  assets/oss.py            # 图片校验、SHA-256 幂等 OSS 上传、公开 URL 验证
  export/excel.py          # CSV/Excel 输出、模板映射、导入前校验
  generation/images.py     # 图片提示词和图片 API 路由
  generation/text.py       # GPT Listing 生成及本地草稿回退
  config.py                # .env 读取和服务配置校验
  http_client.py           # JSON/Multipart HTTP 与有限重试
  models.py                # 统一商品模型
  paths.py                 # resources/ 相对路径解析
  product_utils.py         # 商品规范化和现有排名特征
  seed.py                  # 初始样例 TXT 解析
  validation.py            # 启动前文件、图片、模型和模板检查
resources/
  initial-samples/                # Listing TXT、素材说明和商品图片
  reference-images/                # 详情图视觉参考
  批量导入模板.xlsx
  import_mapping.json      # 版本化模板列映射
  image_prompt_template.txt # 跨商品复用的生图提示词模板
  image_modules.json       # 配置驱动的图片槽位与通用任务说明
  pipeline_config.json     # 非敏感路径配置
  product_facts.json       # 不允许 GPT 猜测的业务字段
tests/
output/
amazon_browser_collect.py
api_model_probe.py
mvp_pipeline.py
run_pipeline.py
```

代码使用项目相对路径。内网 Elasticsearch 地址由 `.env` 的 `AMAZON_ES_URL` 提供，不写死在 Python 代码中。浏览器查询必须由主流程根据 `Suggested Title | English` 动态传入。

生图模板和图片模块位于 `resources/`，不包含具体商品名称、尺寸、颜色、部件或场景。运行时会从当前初始样例动态注入标题、五点、描述和素材说明；更换商品不需要修改 Python 代码。

## 安装

```powershell
.\install.bat
```

或：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium
```

主要依赖为 Playwright、Pillow、openpyxl 和阿里云官方 `oss2` SDK。

## 单图生图 BAT 入口

将一张待处理商品图放入 `resources/single-image-input/`。该目录必须恰好包含一张
`.jpg`、`.jpeg`、`.png` 或 `.webp` 图片，然后运行：

```powershell
.\run_single_image.bat
```

也可以显式传入图片路径，便于保留默认目录中的测试素材：

```powershell
.\run_single_image.bat --input "D:\path\product.jpg"
```

该入口按“单图识别并生成英文商品描述 -> `ecom_amazon` 当前公开信号 Top1 ->
无结果时本机浏览器回退 -> 视觉模型从 Top1 候选中选择 3 张互补参考图 -> 使用现有
提示词模板生成 4 张图片”执行。结果保存在 `output/single-image/run-时间/`，不会上传
OSS。排障时可追加 `--headed` 显示回退浏览器，或追加 `--skip-images` 仅生成采集、
筛图和提示词审计产物。

## 配置

`.env` 保存敏感配置，并已由 `.gitignore` 排除。不要把实际 Key 写入代码、报告或 Excel。

```dotenv
AMAZON_ES_URL=http://internal-host/index

AIHUB_BASE_URL=https://text-service.example/v1
AIHUB_API_KEY=...
AIHUB_TEXT_MODEL=...
AIHUB_TEXT_FALLBACK_MODELS=...
AIHUB_TEXT_FALLBACK_BASE_URL=...
AIHUB_TEXT_FALLBACK_API_KEY=...
AIHUB_TEXT_FALLBACK_MODEL=...

AIHUB_IMAGE_BASE_URL=https://image-service.example/v1
AIHUB_IMAGE_API_KEY=...
AIHUB_IMAGE_MODEL=...

OSS_ACCESS_KEY_ID=...
OSS_ACCESS_KEY_SECRET=...
OSS_BUCKET_NAME=...
OSS_ENDPOINT=oss-cn-region.aliyuncs.com
OSS_OBJECT_PREFIX=products
OSS_PUBLIC_BASE_URL=https://optional-custom-domain.example
OSS_OBJECT_ACL=
```

备用文本地址和密钥留空时，`AIHUB_TEXT_FALLBACK_MODEL` 默认复用独立生图 API
的地址与密钥，但仍通过 `/chat/completions` 调用文本模型。

`OSS_PUBLIC_BASE_URL` 可不填，此时使用 Bucket 标准 HTTPS URL。`OSS_OBJECT_ACL` 默认留空，程序不会修改对象 ACL；只有确实需要对象级 ACL 时才配置 `public-read` 等值。

## 业务字段

`resources/product_facts.json` 是 SKU、价格、库存等事实的唯一业务输入。这些值不会由 GPT 或示例模板补造。

```json
{
  "spu": "YOUR-SPU",
  "category_id": "TARGET-CATEGORY-ID",
  "weight_kg": 0.25,
  "package_dimensions_cm": "10*20*3",
  "brand_id": "TARGET-BRAND-ID",
  "size_template_id": "",
  "dangerous_goods_code": 1,
  "skus": [
    {
      "sku": "YOUR-SKU-01",
      "spec_1": "color:blue",
      "spec_2": "",
      "spec_3": "",
      "price": 19.99,
      "inventory": 100
    }
  ]
}
```

字段留空时仍会输出 Excel 草稿，但 `platform_import_ready=false`，具体缺项写入 `import_validation.json`。程序会先清空模板原有示例行，不会把示例 SPU、SKU、价格、库存或图片误当成真实数据。

## OSS 行为

1. 上传前使用 Pillow 验证图片可解码、宽高有效。
2. 计算 SHA-256，生成 `products/{spu}/{role}/{sha256}.{ext}` 对象名。
3. 对象已存在时直接复用，不重复上传。
4. 设置正确 MIME 和长期缓存头。
5. 上传后验证无需鉴权的 HTTPS URL。
6. 只有主图和 4 张详情图全部上传且公开可访问，图片字段才通过导入校验。

当前 OSS 配置已经使用合成测试图验证：写入成功、重复上传可复用、公开 HTTPS 返回 HTTP 200。测试没有上传真实初始样例图片。

## 运行

## 启动网页工作台

以下命令均在项目根目录 `D:\cmy\crawler` 的 PowerShell 中执行。
这些基础 Compose 命令用于一般本机开发；基础模式的 worker 从 `storage/taobao-auth` 加载
JSON 登录态，不与维护容器共用浏览器 Profile。需要本机 Docker worker 直接复用持久化淘宝
Profile 时，使用前面的“Windows 本机 Docker 部署（含淘宝登录）”命令；JSON 登录态流程见
后面的 `storage-state` 备用流程。`192.168.0.221` 的正式部署必须使用上面的淘宝 override，
不能省略第二个 `-f` 参数。

### 首次安装

```powershell
Set-Location D:\cmy\crawler
.\install.bat
Set-Location .\frontend
npm ci
Set-Location ..
```

### Docker 全栈启动（基础开发模式）

Docker Engine 启动后，使用 Compose 一次启动 PostgreSQL、Redis、API、Dramatiq worker 和前端：

```powershell
Set-Location D:\cmy\crawler
docker compose up -d --build
docker compose ps
```

访问：

- 前端：<http://127.0.0.1:5173/>
- API 健康检查：<http://127.0.0.1:8000/health>

停止并删除 Compose 容器（保留命名卷）：

```powershell
docker compose down
```

### 本地 API/worker + Docker 数据库启动

如果 API/前端镜像暂时无法从 Docker Hub 下载，可以只用 Docker 启动 PostgreSQL 和 Redis，再用项目的 `.venv` 启动应用进程。先在一个终端执行：

```powershell
Set-Location D:\cmy\crawler
docker compose up -d postgres redis
docker compose ps
.\.venv\Scripts\alembic.exe upgrade head
```

然后分别打开三个 PowerShell 终端：

```powershell
# 终端 1：API
Set-Location D:\cmy\crawler
.\.venv\Scripts\uvicorn.exe app.api.main:app --host 127.0.0.1 --port 8000
```

```powershell
# 终端 2：Dramatiq worker
Set-Location D:\cmy\crawler
.\.venv\Scripts\dramatiq.exe app.worker.actors --processes 1 --threads 2
```

```powershell
# 终端 3：Vite 前端
Set-Location D:\cmy\crawler\frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

检查服务：

```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/v1/platform-templates
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5173/
```

关闭本地 API、worker、Vite 终端时按 `Ctrl+C`，然后停止 Docker 依赖：

```powershell
Set-Location D:\cmy\crawler
docker compose stop postgres redis
```

本次已验证的本地访问地址为 <http://127.0.0.1:5173/>；API `/health` 和模板接口均返回 HTTP 200。

完整流程：

```powershell
.\run.bat
```

显示本机浏览器：

```powershell
.\run.bat --headed
```

只保留本地图片，不上传 OSS：

```powershell
.\run.bat --skip-oss
```

本地数据离线回归：

```powershell
.\.venv\Scripts\python.exe .\run_pipeline.py --offline --products-json .\output\some-run\relevant_candidates.json --skip-visuals --skip-images --skip-copy --skip-oss
```

测试当前文案和图片 API：

```powershell
.\.venv\Scripts\python.exe .\api_model_probe.py
```

运行单元测试：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

网页工作台本地联调（需先启动 PostgreSQL、Redis、API 和 Dramatiq worker；缺少 worker 时导入会停在“等待解析”）：

RAR 导入除 Python 依赖 `rarfile` 外还需要系统解包后端；Docker 镜像已安装 `unar`，非 Docker 环境需确保 `unar`、`unrar` 或 `7z` 可从 `PATH` 调用。

```powershell
.\.venv\Scripts\uvicorn.exe app.api.main:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\dramatiq.exe app.worker.actors --processes 1 --threads 2
cd frontend
npm run dev -- --host 127.0.0.1
```

联调与压力脚本：

```powershell
.\.venv\Scripts\python.exe scripts\api_integration_smoke.py --drain-local
.\.venv\Scripts\python.exe scripts\pressure_smoke.py
```

第一条覆盖批次、商品、版本冲突、校验、确认、运行、worker 和产物下载；第二条
创建 20 商品批次并核对商品数、SKU 行数及 23 个批次/商品产物。脚本使用离线占位
阶段，不会调用采集、文案、生图或 OSS 外部服务。

## 输出

每次运行写入 `output/run-YYYYMMDD-HHMMSS/`：

- `preflight.json`：启动前配置和素材检查。
- `top10_current_public_signals.csv`、`top10.json`：本次商品详情综合排名。
- `images/*.jpg`：成功生成的图片。
- `optimized_listing.json`：生成或回退的 Listing。
- `oss_assets.json`：对象 Key、哈希、公开访问结果，不含凭证。
- `import_validation.json`：Excel 行数、映射版本和全部阻塞字段。
- `批量导入结果.xlsx`：按当前模板生成的草稿或可导入文件。
- `run_report.json`、`完整自动化流程问题报告.md`：完整运行摘要。

Top 10 不足会使运行失败。文案或图片失败时仍保留诊断和草稿；回退文案不能视为 GPT 优化成功。Excel 是否可直接导入由业务字段与 OSS 公网访问校验共同决定。

## 当前边界

- 阶段 0 和阶段 5 已实施。
- Amazon 采集可靠性、统一 Provider 与断点、语义图片向量、内容质量门禁和运行管理仍按 `docs/优化计划.txt` 后续实施。
- 当前 Excel 是现有业务平台模板，不是 Amazon 官方 Flat File。
- Amazon CAPTCHA/robot 页面只记录并回退，不实现验证码绕过。
