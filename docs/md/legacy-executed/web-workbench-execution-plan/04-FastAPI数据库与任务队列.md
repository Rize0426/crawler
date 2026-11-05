# 04 FastAPI、数据库与任务队列

## 前置完成检查：分块 03

运行：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

并确认：

- [ ] TXT、单 ZIP 和多 ZIP importer 契约测试全部通过。
- [ ] 路径穿越、压缩炸弹和损坏图片均在外部 API 调用前被拒绝。
- [ ] 多 ZIP 能产生相互隔离的多个 `ProductDraft`。
- [ ] 字段来源、冲突、确认和版本控制已经实现。

放行条件：导入器可以稳定产出草稿，且 Pipeline 已完成商品级输入隔离。

## 本阶段目标

使用 FastAPI、PostgreSQL、Redis 和 Dramatiq 建立可持久化、可重试、可观测的批次任务后端。

预计：5-7 个工作日。

## 固定组件

- PostgreSQL：业务数据、状态、错误、幂等记录和产物索引。
- Redis：Dramatiq broker、短期进度缓存、分布式锁和限流计数。
- Dramatiq：默认队列。若正式选用 RQ，应在本阶段开始前整体替换，不允许同时运行两种队列。
- SQLAlchemy 2 + Alembic：数据访问和迁移。
- FastAPI + Pydantic v2：API 和 OpenAPI。

## 数据表

至少建立：

- `batches`
- `products`
- `product_fields`
- `skus`
- `assets`
- `imports`
- `pipeline_steps`
- `job_attempts`
- `artifacts`
- `validation_issues`

状态、重试次数、输入哈希、配置版本、创建/更新时间必须落 PostgreSQL。Redis 丢失后系统应能从 PostgreSQL 重建可执行任务。

## API

```text
POST   /api/v1/batches
GET    /api/v1/batches
GET    /api/v1/batches/{batch_id}
POST   /api/v1/batches/{batch_id}/imports
GET    /api/v1/batches/{batch_id}/imports/{import_id}
POST   /api/v1/batches/{batch_id}/products
GET    /api/v1/products/{product_id}
PATCH  /api/v1/products/{product_id}
POST   /api/v1/products/{product_id}/confirm
POST   /api/v1/batches/{batch_id}/bulk-update
POST   /api/v1/batches/{batch_id}/validate
POST   /api/v1/batches/{batch_id}/run
GET    /api/v1/batches/{batch_id}/events
POST   /api/v1/products/{product_id}/retry
POST   /api/v1/batches/{batch_id}/cancel
GET    /api/v1/batches/{batch_id}/artifacts
GET    /api/v1/artifacts/{artifact_id}/download
```

`PATCH` 使用版本号或 ETag 乐观锁。上传与运行分离；创建导入记录后异步解析，用户确认后才允许提交运行。

## Dramatiq 任务设计

- 每个商品为一个顶层 actor，内部按 Pipeline 阶段推进。
- actor 参数只传 ID，不传大型 JSON、图片字节或密钥。
- worker 从 PostgreSQL 读取最新且已确认的数据快照。
- 每阶段写入开始、成功、失败、耗时、attempt 和幂等键。
- 只对超时、429、502、503 等可恢复错误自动重试；业务校验错误不重试。
- 使用 Redis 锁防止同一商品同一阶段并发执行。
- 批次内并发默认 2-3 个商品，文本、生图、浏览器和 OSS 分别限流。
- 取消只阻止未开始阶段；正在调用的外部请求在安全点结束后标记取消。

## Docker Compose

开发 Compose 至少启动：

```text
postgres:16
redis:7
api
worker
```

数据库和 Redis 必须配置健康检查；API/worker 等待依赖健康后启动。凭证放 `.env`，示例文件只包含占位值。

## SSE 与恢复

- PostgreSQL 保存完整状态；Redis Pub/Sub 可用于即时通知，但不能作为唯一事件记录。
- SSE 推送状态摘要，不推送日志全文和敏感信息。
- 前端断线后通过 `GET /batches/{id}` 恢复，再重新订阅。
- worker 重启时扫描 `queued/running` 且租约过期的步骤，安全重新入队。

## 自动检查

示例命令在实际 Compose 文件落地后执行：

```powershell
docker compose up -d postgres redis
docker compose ps
docker compose exec postgres pg_isready
docker compose exec redis redis-cli ping
docker compose run --rm api alembic upgrade head
docker compose run --rm api pytest -q
docker compose run --rm worker python -m app.workflow.smoke_test
```

还应执行：停止 worker、任务恢复、Redis 清空、重复投递和两个 worker 抢同一商品的故障测试。

## 本阶段完成检查

- [ ] Alembic 可从空数据库升级到 head，也能执行一次降级/再升级演练。
- [ ] PostgreSQL 和 Redis 健康检查通过。
- [ ] API、worker 使用同一代码和配置版本。
- [ ] 重复消息不会重复执行已成功阶段。
- [ ] Redis 清空后可依据 PostgreSQL 恢复任务状态。
- [ ] worker 中断后任务可恢复或明确失败。
- [ ] 单商品失败不会终止同批其他商品。
- [ ] OpenAPI 已生成且不暴露密钥字段。

全部通过后才能进入分块 05。
