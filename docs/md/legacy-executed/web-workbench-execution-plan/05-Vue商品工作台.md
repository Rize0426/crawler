# 05 Vue 商品工作台

## 前置完成检查：分块 04

运行：

```powershell
docker compose ps
docker compose exec postgres pg_isready
docker compose exec redis redis-cli ping
docker compose run --rm api alembic current
docker compose run --rm api pytest -q
```

并确认：

- [ ] API、worker、PostgreSQL 和 Redis 均健康。
- [ ] OpenAPI 文档可访问并包含批次、商品、导入和产物接口。
- [ ] 重复投递、worker 中断和 Redis 清空恢复测试通过。
- [ ] 后端支持乐观锁，能返回明确的版本冲突响应。

放行条件：前端不需要通过直接访问数据库、共享目录或解析 worker 日志完成任何核心操作。

## 本阶段目标

实现 Vue 3 表单工作台，让用户在不打开命令行的情况下完成批量导入、修正、提交、查看进度和下载结果。

预计：4-6 个工作日。

## 技术实现

- Vue 3 Composition API + TypeScript + Vite。
- Element Plus。
- Pinia 只保存页面选择、未提交 UI 状态和用户偏好。
- TanStack Query 管理服务端数据，不在 Pinia 重复维护批次真相。
- 使用 OpenAPI 生成客户端和类型；CI 检查生成代码是否过期。

## 页面

### 1. 新建批次

- 手工新建商品。
- 拖入图片、TXT、单 ZIP 或多个 ZIP。
- 显示文件数量、总大小、限制和解析状态。
- 每个 ZIP 形成一个商品条目，失败项可以替换或移除。

### 2. 批次审核

- 左侧商品列表，显示完整、警告、错误和待确认数量。
- 右侧分区表单：基础字段、Listing、图片、SKU、校验。
- 五点描述是五个独立输入项并可排序。
- 图片显示角色、缩略图、尺寸和来源；主体图与风格参考图分开。
- SKU 使用稳定行高的可编辑表格，默认一行。
- 自动字段显示来源；冲突必须逐项选择。
- 支持批量填写品牌、类目、危险品编码等公共字段。

### 3. 执行进度

- 显示已完成商品数/总商品数，不能只有一个模糊百分比。
- 显示各阶段数量、单商品当前阶段、耗时和失败原因。
- SSE 断线自动重连，重连前先刷新批次详情。
- 支持商品级重试和批次取消。

### 4. 结果中心

- 下载批次可导入 Excel、完整草稿 Excel 和校验报告。
- 查看每个商品的 Listing、Top 10、图片和单商品 Excel。
- 明确显示商品数、SKU 行数、可导入行数和阻塞行数。

## 表单行为

- 输入防抖保存，但离开页面前必须确保保存请求完成。
- 更新携带版本号；收到 409 时显示差异，不自动覆盖。
- “保存草稿”不运行外部流程。
- “确认并运行”前调用后端 validate，不只依赖前端校验。
- 视觉推测字段必须可见标注并要求确认。

## 自动检查

```powershell
cd frontend
npm run type-check
npm run lint
npm run test
npm run build
```

增加浏览器端到端测试：多 ZIP 上传、商品切换、冲突处理、批量字段、保存恢复、提交运行、SSE 断线恢复和结果下载。

## 本阶段完成检查

- [ ] 前端类型从当前 OpenAPI 生成，未手写重复接口类型。
- [ ] 多 ZIP 导入后每个商品能独立编辑。
- [ ] 商品/SPU 数与 SKU 行数在所有页面明确区分。
- [ ] 保存冲突不会静默覆盖用户输入。
- [ ] 刷新页面后草稿、解析状态和运行状态可恢复。
- [ ] 前端不处理可信 ZIP 解压，不接触 API/OSS 密钥。
- [ ] type-check、lint、单测、构建和关键 E2E 全部通过。

全部通过后才能进入分块 06。
