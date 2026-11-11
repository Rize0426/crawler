# 橙色装饰框主图模板 v1

状态：已接入妙手中文批次表单与流水线。执行计划及实施结果见仓库根目录 `MAIN_IMAGE_TEMPLATE_PLAN.md`。

| 文件 | 用途 |
| --- | --- |
| `source-reference.png` | 用户提供的参考原图，1254×1254 |
| `template-background.png` | 去除主标题、副标题和三个动态参数值的底板；保留边框、装饰和“材质 / 颜色 / 尺寸参考”标签，副标题底板本地重绘 |
| `layout.json` | 生产区域坐标、默认值、底板校验值与资源路径 |
| `NotoSansSC-VF.ttf` / `OFL.txt` | 可变中文字体及 SIL Open Font License，跨平台使用同一字体 |
| `production-tests/comparison-480.png` | 通过生产渲染函数生成的五、六、七字标题并排样张 |
| `production-tests/report.json` | 生产字段、实际边界、显示颜色、源图与模板资源哈希 |
| `preview-local-1254.png` | 初版直排样张，保留用于比较 |
| `preview-local-480.jpg` | 初版直排样张的 480 成品 |
| `curve-tests/comparison-480.png` | 设计阶段参考图与五、六、七字本地弧形标题对比，每格原始大小为 480×480 |
| `curve-tests/font-comparison.png` | 参考字形与三种本机字体的效果对比 |
| `curve-tests/title-{5,6,7}-480.png` | 五、六、七字测试成品；同时提供 1254 PNG 和 480 JPEG |
| `curve-tests/product-sample-480.png` | 带干净白底商品主体的弧形标题样图 |
| `curve-tests/long-colors-480.png` | 四个长色名从末项递减，最后显示前两项的样图 |
| `curve-tests/report.json` | 字段变化、实际文字边界、显示和省略的颜色、字体路径及底板哈希 |

模板坐标以左上角为原点，矩形为 `[left, top, right, bottom]`。中部白色区域可以直接合成干净的白底商品图，无需抠掉商品自身白色部件。

样张商品使用仓库已有 `output/product-processing-check/white-main.jpg`。样张标题、材质、颜色和尺寸均为排版演示值，不是对该商品事实的识别或确认。

底板沿用最初 1254 参考图的装饰框和固定底栏标签，副标题底板本地重绘。当前生产渲染使用 Noto Sans SC 700 字重，保留字体原生抗锯齿，不再模糊并二值化字形；同时收细多层描边，保留复杂字的小间隙。逐字倾斜、拱形基线和渐变填充继续保留。历史弧形样张使用 850 字重和圆化笔画，不能代表当前复杂字的清晰度。

独立主标题直接取提取到的商品名称，允许人工改动，不修改中文商品标题。商品处理在同一次模型识别中判断玩具类型并生成副标题，如“创意按压摆件”“创意旋钮玩具”；类型不明确时使用“创意玩具”，不预设按压玩法。未经过商品处理的草稿也默认“创意玩具”。材质默认 PLA，所有字段以人工最终保存值为准。颜色最多取前四项，再按固定字号实测宽度，从末项逐项去掉直至单行可容纳；不删除表单的完整颜色列表。

商品处理对明确为圆形底面的商品，将唯一标注的宽度或直径同时用于长、宽；非圆形或形状不明确时不补全。按压前后等不同状态的整体高度取最小值填入表单，完整原文（所有状态尺寸、标签及单位）保留在尺寸明细中，不以部件尺寸替代整体尺寸。已人工修改的表单值不被覆盖。

动作原文引用或标题与模型抄录的动作文本不一致时，不再拦截商品处理，也不追加修复模型请求。保留动作字段及原始证据，并在处理提醒与商品属性中注明“需人工确认”；非法尺寸、越界图片索引等结构错误仍执行校验。

本轮把“焦糖棕”改成“奶茶棕”，把尺寸中的 76 改成 86。普通颜色列表最终显示“奶茶棕/奶油白/番茄红”；长色名最终显示“焦糖牛奶棕/奶油米白色”。五字、六字、七字标题均能放入安全区。480 成品主副标题清楚，但底栏文字约 10–11.5 px，缩略图中仍较难读。1254 母版用于保留排版质量，不能补回 480 参考图没有的字形细节。

重新制作素材：

```powershell
.venv/Scripts/python.exe scripts/prepare_decorative_main_template.py --reference "参考图绝对路径.png" --sample-product "白底商品图绝对路径.jpg"
```

重新生成生产样张：

```powershell
.venv/Scripts/python.exe -m scripts.verify_main_image_template
```

重新生成设计阶段弧形对照（不会更新生产代码）：

```powershell
.venv/Scripts/python.exe scripts/render_curved_main_template.py --reference-480 resources/main-image-templates/orange-frame-v1/curve-tests/uploaded-reference-480.png --sample-product output/product-processing-check/white-main.jpg
```

生产入口为 `app/generation/main_template.py`，从 `layout.json` 读取安全区，使用随附字体。主标题最大字号 186、逐字旋转 ±11°，副标题 ±3°。当前中文渲染版本为 `orange-frame-arc-v3`，英文渲染版本为 `orange-frame-en-v2`，模板、字体和渲染版本均参与流水线缓存。批次与单图网页、命令行入口均传入模板字段；单图没有已确认的材质、组成色和尺寸时保持留空。旧直排样张与 `curve-tests/` 保留用于历史对比。

生产图文主图替换 XLSX K 列“主图位置1”，也作为 P 列“商品详情图”首张。纯白主图作为第二张，保留四张详情图。没有图文主图时导出报错，不以旧图或白底图代替。

脚本仅在本地读取图片、渲染和保存素材，不调用模型、网络、数据库或应用接口。旧素材准备脚本可能写入初版直排配置；重新准备底板后须复核生产安全区，不能直接覆盖已验收的布局。
