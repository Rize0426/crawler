# 商品物料工作台 UI/UX 升级

As of 2026-11-05

## 1. 源码分析

- 技术栈：Vue 3.5、Vue Router 4、TypeScript、Vite 7、Pinia 3、TanStack Vue Query 5。
- 组件与图标：沿用 Element Plus 2 与 lucide-vue-next，不增加第三方运行依赖。
- 样式体系：全局 CSS 与 Element Plus CSS 变量，无 Tailwind。通用布局、表格、表单、素材、预览和响应式集中在 `frontend/src/styles.css`。
- 路由不变：`/`、`/batches/:batchId`、`/single-image`、`/single-image/new`、`/single-image/jobs/:jobId`。
- 批次工作区含批次审核、执行进度、结果中心三个视图，覆盖商品/SKU 编辑、素材管理、导入解析、定价、图片重试、主体复核、小红书配置、XLSX/ZIP 下载和产物预览。
- API 仍集中在 `frontend/src/api/client.ts`。批次使用 Vue Query，单图任务沿用原 EventSource 和轮询机制。未改变请求、响应、服务端状态或存储契约。

## 2. 设计方向

定位为高密度商品物料生产工具，不增加营销首页、不存在的导航或伪造的生产阶段。

- 石墨色导航、浅灰工作区、白色内容表面、蓝色主要操作。
- 通过细边框与排版区分层次；减少 SKU 和素材区的嵌套卡片。
- 页面头统一主要动作、标题、元数据；面包屑体现现有路由层级。
- 生产数据始终来自原有数据绑定，不增加虚构趋势、完成率或汇总。
- 原始商品图片用于商品导航；生成结果仍按实际槽位、状态与错误信息展示。

## 3. 统一设计规范

| 项目 | 规范 |
| --- | --- |
| 页面/内容背景 | `#f7f8fa` / `#ffffff` |
| 导航背景 | `#202228` |
| 主操作 | `#3568db`，浅色态 `#eff4ff` |
| 主要/次要/辅助文字 | `#20242c` / `#687180` / `#858c98` |
| 边框 | `#e4e7ec`，弱分隔 `#eef0f3` |
| 成功/警告/失败 | `#218454` / `#a36716` / `#c64141` |
| 字体 | 系统字体，兼容 PingFang SC / Microsoft YaHei |
| 字号 | 页面标题 23px；模块标题 13–14px；正文/表格 12–13px；辅助 11px；统计 28px |
| 间距 | 4/8/12/16/20/24/32px，定义 `--space-*` Token |
| 圆角 | 模块与单个成果 8px；控件 5–6px；不做大圆角装饰 |
| 阴影 | 常规区块无明显阴影，仅弹窗保留轻量层次 |
| 图标 | 沿用 Lucide 线性图标，常规 15–18px，无 Emoji |
| 响应式 | 桌面 216px 可收起导航；较窄桌面 64px 图标导航；移动端顶部导航；数据表保留横向滚动 |
| 键盘/动态效果 | 可见焦点、按钮名称、导航 aria-current、折叠 aria-expanded、尊重减少动态效果偏好 |

状态外观只映射现有服务端状态。草稿、排队、取消、待执行为中性；执行阶段为蓝色；部分完成/阻塞/限流为警告；失败为红色；完成为绿色。未知状态仍展示原始值。未改变任何状态流转，也未新增固定百分比。

## 4. 公共组件

- `PageHeader.vue`：页面标题、说明、元数据和动作插槽；详情标题保留原文 Tooltip。
- `StatCard.vue`：真实统计和图标，加载时不以零冒充结果。
- `StatusBadge.vue`：小尺寸语义状态标签，含文字与状态点。
- `EmptyState.vue`：清晰空态与真实操作入口，区别无数据和加载失败。
- `statusTone.ts`：集中维护外观映射，不修改业务状态。

继续使用 Element Plus 的表格、输入、分段选择、Tooltip、确认框、对话框、消息和上传组件，不创建重复的包装层。注册现有 `v-loading` 指令，使页面已存在的加载状态正确显示。

## 5. 各页面改造

- 全局：品牌与可折叠导航、路由选中态、面包屑、统一留白；不增加未实现入口。
- 批次列表：三项原有统计、紧凑行高、名称链接、数据源标签、语义状态、数值右对齐、悬停反馈；保留全部字段、自适应列宽、固定操作列和横向滚动。删除取消不再产生未处理的 Promise；创建失败展示原始错误。
- 生图历史：统计与批次列表统一；商品缩略图、任务标题、任务 ID、状态、结果数和时间完整保留。进行中任务仍不可直接删除。
- 生图创建：独立原图区和设置区、限高预览、文件名/大小反馈、统一输入与提交动作。文件格式、上传请求、可选文案和 OSS 选项不变。
- 生图结果：完整六槽位网格、真实阶段/计数、生成/等待/失败反馈；保留取消、整任务重试、单槽位重试、复制 URL 和下载。
- 批次工作区：商品导航使用原有素材预览接口展示缩略图；统一字段、SKU、图片槽位、定价和导入异常样式。保持原有商品列表与表单独立滚动。
- 进度与结果：统一状态外观、成果区块、阻塞详情、图片预览和产物表；保留原下载链接、所有导出配置、审计详情与人工复核操作。
- 窄屏：操作按钮两列布局，压缩详情标题；短屏减少导航高度，保证编辑区仍可使用。

## 6. 实际文件清单

修改：

- `frontend/src/App.vue`
- `frontend/src/main.ts`
- `frontend/src/styles.css`
- `frontend/src/views/BatchListView.vue`
- `frontend/src/views/BatchWorkspaceView.vue`
- `frontend/src/views/SingleImageHomeView.vue`
- `frontend/src/views/SingleImageGenerationView.vue`
- `frontend/src/views/BatchWorkspaceAssets.test.ts`：浅渲染时显式保留共享页面头与状态组件，原断言不删减。

新增：

- `frontend/src/components/PageHeader.vue`
- `frontend/src/components/StatCard.vue`
- `frontend/src/components/StatusBadge.vue`
- `frontend/src/components/EmptyState.vue`
- `frontend/src/components/workspaceUi.test.ts`
- `frontend/src/utils/statusTone.ts`
- `scripts/verify_frontend_ui.cjs`
- `docs/frontend-ui-upgrade.md`

没有修改 `package.json`、锁文件、API client、路由、数据库、认证或后端文件。工作区出现的其他后端改动不属于本次 UI 工作，未触碰或回退。

## 7. 测试与复现

```powershell
cd D:\cmy\crawler\frontend
npm run lint
npm test
npm run build
cd D:\cmy\crawler
node scripts/verify_frontend_ui.cjs
```

`verify_frontend_ui.cjs` 使用已有 Playwright 运行时；可用 `CODEX_NODE_MODULES` 指定其他安装目录，不增加项目依赖。占用 5187/5188 两个临时端口，退出时关闭。

- 单元与交互回归：原有 71 项，加 17 项共享组件/状态检查，共 88 项。
- 类型检查：`vue-tsc --noEmit`。
- ESLint：零警告要求。
- 生产构建：沿用原脚本（OpenAPI 类型生成、类型检查、Vite build），生成的 API 类型无实质差异。
- 浏览器布局：5 类页面 × 8 组尺寸 = 40 项主检查；另检查批次进度及结果页。
- 尺寸：1920×1080、1600×900、1366×768、1024×768、768×1024、390×844、320×568、1440×600。
- 检查内容：横向溢出、按钮越界、图片加载、编辑区高度、工作区滚动及浏览器运行错误。
- 独立浏览器交互：导航折叠/展开、取消删除、确认删除、新建批次、上传预览、提交生图、六槽位、空态、原始 API 错误详情。

最终执行结果：8 个测试文件、88 项测试全部通过；ESLint 零警告；类型检查和生产构建成功。40 项主布局检查与 9 类浏览器交互均通过，改版后页面没有 JavaScript 运行错误或控制台警告。`git diff --check` 通过。

前端开发预览已启动在 `http://127.0.0.1:5173`，仍指向原先的 8000 端口 API。页面不会注入测试数据；后端未启动时真实列表显示请求错误。`/single-image/new` 可直接查看上传与参数布局。预览日志位于 `.review-artifacts/ui-upgrade/dev-server*.log`。

浏览器测试只在测试上下文拦截请求。测试数据不进入应用源码、不替换真实 API、不写入真实数据库，不会实际消耗生图额度。

## 8. 改版前后截图

位置：`.review-artifacts/ui-upgrade/`。

- `before-*`：使用当前 Git HEAD 的原版页面和样式临时启动，与新版使用相同的独立测试数据。
- `after-*`：当前修改后的源码。
- 1600px 桌面与 390px 移动端包含批次列表、生图历史、生图创建、生图结果、批次审核、批次结果的配对截图。
- `after-empty.png`、`after-error.png`：空态与请求失败。
- `results.json`：布局指标、交互检查和控制台结果。

截图中的记录是明确隔离的测试样本，不代表真实业务数据。

## 9. 验证边界与未完成项

本机检查时未运行项目 API、数据库和 worker 容器。因此以下不能声称已完成真实端到端联调：付费模型实际生成、OSS 实际上传/公网验证、真实业务数据的创建/删除、后端文件导入解析，以及真实 XLSX/ZIP 的生成和下载内容校验。

现有业务交互在单元测试与独立浏览器测试中验证；接口定义、参数、数据绑定与原导出链接保持不变。启动现有服务后仍应使用专门的验收批次完成真实联调。

## 10. 后续建议

- 服务启动后，以独立测试批次进行淘宝/Amazon、三种模板、生图与导出的端到端验收。
- 数据量进一步增长时，再根据真实分页 API 考虑搜索/筛选/服务端分页；本次不引入伪分页或不完整统计。
- 可将共享组件测试与隔离浏览器检查接入 CI；截图基准应显式更新，不自动覆盖真实产品数据。
