# 视觉解析与表单填充重构执行看板

> 任务范围：仅处理商品导入的视觉解析、TXT 表单提取、图片角色映射及其直接测试。
> 约束：不得修改 `resources/image_prompt_template.txt` 与 `resources/image_prompt_template_Chinese.txt` 的中文提示词主体。

## 进度

- [x] 确认相关目录与调用链：`app/vision`、`app/importers`、`app/worker`、`app/export`
- [x] 记录两套生图提示词模板初始 SHA-256，实施后复核未变化
- [x] 增加多图片 + TXT 的视觉 API 解析契约
- [x] 增加 `gpt-5.6-sol` 主模型与 `gpt-5.5` 备用模型的超时/JSON 重试防御
- [x] 将 `form_data` 与图片分类结果映射到商品草稿/Excel 导出
- [x] 保留并验证本地规则降级与白底主图兜底
- [x] 补充中文注释、单元测试并执行相关测试
- [x] 复核提示词模板哈希、git diff 与执行范围

## 校验记录

- `resources/image_prompt_template.txt`: `EAC316DA62DD60BF31EEE0D5DE3A031C49A024980D264D6CDAF1F2D0DC76B09E`
- `resources/image_prompt_template_Chinese.txt`: `3F5F7A250B02C1CB248DF605ED1C84C6EAE4D479C72BE131E5A475E913AA163F`
- 2026-09-21：已完成相关文件范围检查，尚未修改代码。
- 2026-09-21：完成多图视觉 API、表单回填、资产角色映射与重试降级实现。
- 2026-09-21：相关测试 `92 passed`；包含表单到草稿/Excel 回填测试。
- 2026-09-21：恢复原有模板 `spec_2_image` 兼容逻辑；补充 `form_data` 到标题、描述、SKU、价格、库存的安全回填与导出层兜底。
- 2026-09-21：模板哈希复核未变化；`git diff --check` 与 Python 编译检查通过。
