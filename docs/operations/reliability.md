# 可靠性检查与恢复

## 健康状态

- `GET /health` 只判断 API 进程存活，继续返回 `status: ok`。
- `GET /ready` 实际检查 PostgreSQL 与 Redis；任一不可用返回 HTTP 503。
- `/ready` 的 `recovery` 包含本 API 进程最近扫描尝试、成功时间及异常类型，不返回连接信息。

API 启动后每 15 秒直接执行一次恢复扫描，不依赖 Redis 中保存的定时消息，也不占用业务 worker 的执行槽位。多个 API 进程由 Redis 时间桶去重；数据库派发令牌和任务锁继续负责防止重复执行。Redis/数据库故障时循环记录错误并继续尝试；“扫描成功”不代表业务商品已执行完成。

队列丢失演练只在隔离测试部署运行：

```powershell
.\scripts\ops_recovery_smoke.ps1 -ConfirmQueueLoss
```

该命令会清空当前 Compose Redis 数据库，再等待独立扫描自动恢复，最多等待 90 秒。不要对业务环境做清空演练。

## 备份与恢复

从正确的 Compose 项目工作目录执行，并保留所需的 `COMPOSE_FILE` / `COMPOSE_PROJECT_NAME` 环境设置：

```powershell
.\scripts\ops_backup.ps1 -OutputRoot .\backups
.\scripts\ops_restore.ps1 -BackupDirectory .\backups\<timestamp> -ConfirmRestore
```

脚本从现有容器识别 PostgreSQL 数据库、管理员及实际存储卷。若 API 指向其他数据库，或存储不是直接挂载在 `STORAGE_ROOT` 的命名卷，会拒绝操作，要求使用相应部署的专门流程。

备份期间会暂停原先正在运行的 API、worker、image-worker 与前端，完成数据库和文件快照后恢复这些服务。运行前应安排短暂停机窗口；已停止的服务不会被擅自启动。

恢复在任何数据覆盖前，校验两个备份文件的 SHA-256，并检查归档可读取。随后停止全部上述写入服务，依次恢复数据库和文件卷。每个 Docker/数据库命令失败都会立即终止。若覆盖已经开始但未完成，业务服务保持停止，避免在不一致的数据上运行；修复或重新恢复后再启动。SHA-256 用于完整性检查，不证明备份来源可信。

## 回归与容量基线

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe scripts\api_integration_smoke.py --drain-local
.\.venv\Scripts\python.exe scripts\pressure_smoke.py
.\.venv\Scripts\python.exe -m scripts.export_openapi
cd frontend
npm test -- --reporter=dot --silent
npm run lint
npm run build
```

两个离线冒烟命令使用当前 PostgreSQL 实例里的随机 `smoke_*` schema 和临时文件目录，结束后清理。数据库账号需要创建 schema 的权限。测试实例运行真实 HTTP 路由、校验、并发版本检查、持久派发令牌、worker 阶段与 XLSX 下载；队列发送被替换为本地接收，模型、采集和 OSS 调用被禁用，不触及业务 schema 或 Redis 队列。

容量脚本验证 20 商品上限、20 SKU、终态和产物数量，是串行离线容量基线，不代表真实外部模型吞吐量。

不带 `--drain-local` 的 API 冒烟连接 `--base-url` 指定的服务，只做表单和图片上传、保存、校验、确认。只有显式传入 `--run-workers` 才运行在线 worker，该模式可能调用外部服务并产生费用。

## 模型用量

```powershell
.\.venv\Scripts\python.exe scripts\usage_summary.py --storage-root .\storage
```

HTTP 诊断仅记录供应商返回的白名单 token 计数，不记录提示词或凭证。脚本从任务的 `*diagnostics.jsonl` 按模型和主机汇总请求、失败请求、输入/输出/缓存 token，并单列有用量返回的请求数。缺失用量不等于零消耗；旧日志、未完成的响应和供应商未返回的计费信息无法补算。结果用于诊断和成本观察，不替代供应商账单。

## 列表接口

`GET /api/v1/batches` 与 `GET /api/v1/single-image-jobs` 保留数组响应，增加 `limit`（默认 50，最大 200）及 `offset`（默认 0）。调用方需分页读取，前端提供“加载更多”，统计标签明确表示已加载范围。商品详情预取资产，单图历史页批量读取文件，避免每个商品/任务再发一条资产查询。
