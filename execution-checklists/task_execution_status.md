# 任务执行检查清单

## 模块一：基础信息解析与分级抽取
- [x] 定位 actors.py、文本导入器及相关测试
- [x] 合并多个 TXT 文件上下文
- [x] 完成本地别名/数值解析与缺失字段降级抽取
- [x] 已有五点描述或英文标题时跳过文案生成
- [x] 模块一测试与回归校验

## 模块二：Excel 导出与规格2适配
- [x] 定位 Excel 导出模块及相关测试
- [x] 规格2非必填校验与空值兼容
- [x] 单规格单行、双规格拆行映射
- [x] 模块二测试与回归校验

## 模块三：图片 OSS 上传与聚合分发
- [x] 定位图片上传、聚合及下游同步代码
- [x] 全量图片上传 OSS 并统一 URL
- [x] 白底主图识别与首位降级策略
- [x] detail_images/banner_images 统一去重排序
- [x] 数据库、Excel、API 下游适配
- [x] 模块三测试与回归校验

## 最终校验
- [x] 运行相关单元测试
- [x] 检查提示词模板主体未被修改
- [x] 完整勾选本清单并汇报结果

## 本次补充：英文 Listing 与 TXT 多 SKU
- [x] 核对用户提供 TXT 的英文区块边界
- [x] 英文标题严格读取 `【Suggested Title | English】`
- [x] 英文产品描述严格读取 `【Product Description | English】`
- [x] 英文搜索词严格读取 `【Search Terms | English】`
- [x] 中文区块不会回填英文 Listing 字段
- [x] 按归一化标签解析多个 SKU、规格、价格和库存
- [x] 前端规格2改为非必填，保留有值时的格式校验
- [x] 白底标记图不受角色名影响，统一排在 OSS 详情/轮播首位
- [x] 缺少英文区块时阻止中文通用标题回填英文栏位
- [x] 相关 Python 测试、前端类型检查和前端测试完成
- [x] 复核模板哈希与本次 git diff 范围
- [x] 按用户要求移除导入监控中的视觉 `warnings` 提示展示
- [x] 未运行额外测试（用户明确要求无需测试）

## 本次校验记录
- 用户 TXT 实测：英文标题、英文产品描述、英文搜索词均来自对应 English 区块；解析出 `SKU-001-S`、`SKU-001-M` 两个变体。
- `.venv\\Scripts\\python.exe -m pytest tests/test_web_contracts.py::ImporterTests -q`：9 passed。
- `.venv\\Scripts\\python.exe -m pytest tests/test_core_optimizations.py tests/test_pipeline.py tests/test_batch_excel.py -q`：47 passed。
- `.venv\\Scripts\\python.exe -m pytest tests/test_web_contracts.py::ImporterTests -q`：9 passed。
- `.venv\\Scripts\\python.exe -m pytest -q`：102 passed，3 failed；失败项为工作区已有淘宝持久化 Profile 测试与当前实现不一致，与本次改动无关。
- `frontend`: `npm run type-check` 通过；`npm test -- --run`：1 passed。
- `resources/image_prompt_template.txt` SHA-256：`EAC316DA62DD60BF31EEE0D5DE3A031C49A024980D264D6CDAF1F2D0DC76B09E`。
- `resources/image_prompt_template_Chinese.txt` SHA-256：`3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`。

## 本次补充：新 TXT 标签与资产说明隔离
- [x] 新增中英文 Listing 标签归一化解析
- [x] 修正资产说明 TXT 不得进入五点描述
- [x] 视觉文本兜底仅读取明确 Listing 五点区块
- [x] 中文 Listing 字段写入审计字段并按缺失项翻译
- [x] seed/pipeline 兼容新标签格式
- [x] 添加并运行新格式、资产隔离和翻译聚焦测试
- [x] 检查提示词模板未修改并记录最终校验

## 本次补充校验记录
- [x] 精确 `【五点描述｜中文】` 的五条源文进入 `bullets_zh`，翻译后写入五个 `listing.bullet_points`。
- [x] 翻译后的 `ProductDraft` 完成 JSON 序列化往返，前端表单字段仍保留五条英文值。
- [x] 中文 Listing/翻译聚焦测试：`7 passed`。
- [x] `tests/test_web_contracts.py`：`29 passed`，另有 2 个既有 FastAPI 弃用警告。
- [x] `resources/image_prompt_template.txt` SHA-256 保持 `EAC316DA62DD60BF31EEE0D5DE3A031C49A024980D264D6CDAF1F2D0DC76B09E`。
- [x] `resources/image_prompt_template_Chinese.txt` SHA-256 保持 `3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`。
