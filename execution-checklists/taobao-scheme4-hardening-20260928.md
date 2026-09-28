# 淘宝方案四加固执行看板

> 日期：2026-09-28
> 范围：仅修改淘宝采集、持久 Profile 部署配置与定向测试；不读取或修改任何图片提示词主体。

## 任务进度

- [x] 锁定淘宝搜索、Profile 挂载、部署配置和定向测试文件
- [x] 确认登录态实际位于外部卷 `taobao_profile`，容器路径 `/data/taobao-profile`
- [x] 建立受保护提示词文件任务基线
- [x] 修复搜索分页参数导致重复请求第一页的问题
- [x] 增加请求预算、自适应冷却和跨任务门禁熔断
- [x] 将新参数接入淘宝 Docker override，并保持 Profile 挂载不变
- [x] 增加分页、冷却、预算和熔断的中文注释测试
- [x] 运行淘宝定向测试与相关回归测试
- [x] 修复独立审查发现的跨任务间隔与风控状态失败关闭缺口
- [x] 分析方案一与当前 Profile/Playwright 架构的冲突和有效性
- [x] 分析其他合规、可维护的淘宝数据获取路线
- [x] 复核提示词文件哈希与最终差异范围
- [ ] 确认是否重建并重启当前正在运行的旧 worker 镜像
- [ ] 完成并勾选全部执行项

## 受保护文件基线

- `resources/image_prompt_template_淘宝.txt`：`3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`
- `resources/image_prompt_template_亚马逊英文.txt`：`9BFC197C3915E844D4D43092F718028B20B93E76C8CD011BF5A27E0718AC0435`
- `resources/image_prompt_template_亚马逊中文.txt`：`D5E1F7B73F3058E6400E4170A1BEA8540B5332CE50394EFEDAA452738FDC934B`

## 已确认事实

- 用户截图中的目录保存部署文件，不保存浏览器 Profile 数据。
- 外部卷默认名称为 `taobao_profile`，Docker Desktop 默认物理路径为 `\\wsl$\docker-desktop\mnt\docker-desktop-disk\data\docker\volumes\taobao_profile\_data`。
- 当前已有 3 至 7 秒随机延迟和命中门禁立即停止，但缺少跨任务冷却与持久化熔断。
- 日志出现审计 `page=2`、实际请求仍停留第一页的情况，必须先消除重复导航。

## 方案四实施结果

- 默认每个关键词只访问第一页；深页必须同时显式配置页数与经验证的 offset。
- 深页最终 URL 未变化或商品 ID 高度重复时立即停止并记录 `pagination_duplicate`。
- 搜索和详情共享一小时滚动预算，默认最多 10 次页面导航；耗尽后冷却 30 分钟。
- 命中强门禁后首次冷却 1 小时，连续命中指数增加，最长 6 小时。
- 冷却状态保存在 `taobao_profile/.crawler-risk-state.json`，启动检查位于 Profile 文件锁内。
- 页面完成后的随机间隔持久化到同一状态文件，跨任务仍强制执行；弱风险标记同步延长下一次导航。
- 风控状态读写失败时停止后续导航；共享状态文件不得脱离持久 Profile 文件锁使用。
- 淘宝 override 使用单线程 worker；持久 Profile 模式显式禁用旧 storage-state。

## 校验记录

- 淘宝采集与数据源契约单元测试：26 项通过。
- 淘宝、单图工作流与流水线相关回归：95 项通过，1 项提示词模板固定哈希测试主动排除，2 项子测试通过。
- 未排除的完整回归中仅该固定哈希测试失败；实际哈希在本次任务开始前已与测试常量不一致。
- Docker Compose override 展开成功，worker 为 `--threads 1`，worker 和维护容器均挂载 `taobao_profile:/data/taobao-profile`。
- 当前 `crawler-worker-1` 已由外部启动且未挂载项目代码；最后两处修复尚未重建进运行镜像，等待用户确认后再重启。
