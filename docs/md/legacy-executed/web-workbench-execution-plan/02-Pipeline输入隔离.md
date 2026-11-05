# 02 Pipeline 输入隔离

## 前置完成检查：分块 01

运行：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

并确认：

- [ ] `Batch`、`ProductDraft`、`SkuDraft` 和状态枚举已经存在。
- [ ] 单商品、双 SKU、三商品批次 fixture 可以读取。
- [ ] 空 SKU 不再得到任何示例 SPU/SKU。
- [ ] 所有测试通过，基线输出已归档。

放行条件：测试全绿且基线没有未解释差异。

## 本阶段目标

消除现有 Pipeline 对全局 `resources` 输入和固定 `output/run-*` 目录的依赖，使每个商品都能在独立上下文中运行。

预计：3-5 个工作日。

## 工作内容

### 1. PipelineContext

新建显式上下文，至少包含：

```text
product_id
seed_listing_path
asset_guide_path
seed_images
reference_images
product_facts
import_template_path
import_mapping_path
output_dir
service_options
```

业务函数不再直接读取 `app.paths` 中的商品输入常量。CLI 可以通过 `default_context()` 继续读取现有 `resources`，保持兼容。

### 2. 阶段拆分

将 `run_pipeline.run()` 拆为可单独调用的阶段：

- `validate_input(context)`
- `collect_candidates(context)`
- `rank_candidates(context)`
- `generate_copy(context)`
- `generate_images(context)`
- `upload_assets(context)`
- `export_product(context)`

每个阶段返回结构化结果，不能依赖解析控制台文本判断成功失败。

### 3. 幂等与断点

- 每个阶段使用输入哈希和配置版本生成幂等键。
- 成功阶段保存 manifest；相同输入重试时复用有效产物。
- 原始响应、图片和 Excel 全部写入商品目录。
- 不允许商品 A 读取商品 B 的文件或全局最近一次运行文件。

### 4. 并行隔离测试

使用两个临时商品目录同时运行离线流程，标题、图片、事实和输出均不同。断言输出路径、Listing、图片引用和 Excel 内容不交叉。

## 自动检查

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
rg -n "SEED_TXT|SEED_IMAGE|PRODUCT_FACTS|INITIAL_SAMPLE_DIR" app run_pipeline.py
```

`rg` 结果只允许出现在 CLI 默认上下文、路径配置或测试中；业务阶段函数中出现即不通过。

## 本阶段完成检查

- [ ] 所有商品输入均从 `PipelineContext` 传入。
- [ ] CLI 的原运行方式仍可用。
- [ ] 两商品并行离线测试通过且无文件串用。
- [ ] 重试成功阶段不会重复生成或覆盖有效产物。
- [ ] 阶段返回结构化结果和错误代码。
- [ ] 现有与新增测试全部通过。

全部通过后才能进入分块 03。
