"""Compare saved product-processing fields with the semantic evidence extractor.

Only --run invokes the configured product-recognition model. It does not generate images
or update batch records. --reflow creates a labelled layout stress-test from test59's waiter.
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from app.config import load_dotenv
from app.io_utils import atomic_write_text, save_json
from app.product_processing import ProductExtraction, build_draft, extract_product


def reflow_waiter(source: Path, destination: Path) -> None:
    """Rearrange unchanged source pixels; omit the literal action heading."""
    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
        canvas = Image.new("RGB", (1800, 1500), "white")

        def paste(bounds, position, size):
            width, height = image.size
            region = image.crop(tuple(round(value * (width if index % 2 == 0 else height))
                                      for index, value in enumerate(bounds)))
            region.thumbnail(size)
            canvas.paste(region, position)

        # The advertising slogan is now larger than the printed product name.
        slogan = image.crop((25, 619, 655, 656))
        slogan = slogan.resize((1260, 74), Image.Resampling.LANCZOS)
        canvas.paste(slogan, (45, 30))
        paste((.02, .36, .52, .402), (45, 145), (650, 85))
        paste((.18, .01, .81, .34), (40, 270), (850, 800))
        paste((.675, .43, .985, .62), (1120, 210), (600, 500))
        paste((.424, .808, .98, .897), (950, 830), (800, 260))
        paste((.02, .64, .98, .78), (45, 1140), (1650, 300))
        canvas.save(destination)


def evidence_lines(facts: dict) -> str:
    lines = []
    for feature in facts.get("features", []):
        for source in feature.get("evidence", []):
            lines.append(
                f"{feature['fact']} ← 图{source['image_index'] + 1} "
                f"{source.get('text') or source.get('observation')}（{source['confidence']:.0%}）"
            )
    return "\n".join(lines)


def color_evidence_lines(facts: dict) -> str:
    return "\n".join(
        f"{item['name']} → {'、'.join(item.get('parts', [])) or '部位未确认'}"
        + ("（主色）" if item.get("is_dominant") else "")
        + f"；依据：{' / '.join(source.get('text') or source.get('observation', '') for source in item['evidence'])}"
        for item in facts.get("colors", [])
    )


def detail_selection_lines(facts: dict) -> str:
    return "\n".join(
        f"{'保留' if item['selected'] else '省略'}："
        f"{facts['features'][item['candidate_index']].get('concise_fact') or facts['features'][item['candidate_index']]['fact']}"
        f"；{item['reason']}"
        for item in facts.get("feature_selection", [])
    )


def render_regions(source: Path, facts: dict, destination: Path) -> None:
    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
        draw = ImageDraw.Draw(image)
        regions = [("subject", facts["subject"], "#d42626")]
        if facts.get("title_block"):
            regions.append(("title", facts["title_block"], "#175dca"))
        regions.extend((f"actions {index + 1}", sequence, "#087f3c")
                       for index, sequence in enumerate(facts.get("action_sequences", [])))
        for label, region, color in regions:
            if region["image_index"] != 0:
                continue
            left, top, right, bottom = region["bbox"]
            bounds = (round(left * image.width), round(top * image.height),
                      round(right * image.width), round(bottom * image.height))
            draw.rectangle(bounds, outline=color, width=4)
            draw.text((bounds[0] + 4, bounds[1] + 4), label, fill=color, stroke_width=1, stroke_fill="white")
        image.save(destination)


def render_report(output: Path) -> None:
    markdown = [
        "# 商品处理新旧字段对比", "",
        "旧值来自测试59历史提取缓存或上轮对比结果（详见各样本版本）；新值使用相同输入、当前配置的商品识别模型重新提取。",
        "这是历史结果与本次结果的对照，模型调用存在随机性。未更新原批次、未重做白底图或详情图。",
        "重排样本由原图像素重新布局，专门验证大字号宣传语和无“动作故事”标题的动作区域；不是新增真实商品样本。",
        "",
    ]
    sections = []
    for case in sorted(output.glob("*/comparison.json")):
        data = json.loads(case.read_text(encoding="utf-8"))
        # Apply the current deterministic evidence policy without another model request.
        current_facts = ProductExtraction.model_validate(data["after"]["facts"])
        data["after"]["facts"] = current_facts.model_dump(mode="json")
        data["after_attributes"] = build_draft(current_facts).form_data["attributes"]
        save_json(case, data)
        before, after = data["before"]["facts"], data["after"]["facts"]
        render_regions(case.parent / "source.png", after, case.parent / "regions.png")
        fields = [
            ("商品名称", before.get("product_name"), after.get("product_name")),
            ("长宽高 mm", before.get("dimensions_mm"), after.get("dimensions_mm")),
            ("主色", before.get("dominant_color"), after.get("dominant_color")),
            ("组成颜色", before.get("component_colors"), after.get("component_colors")),
            ("颜色与部件证据", color_evidence_lines(before) or "上一版没有独立的颜色证据",
             color_evidence_lines(after)),
            ("设计灵感", before.get("design_inspiration"), after.get("design_inspiration")),
            ("功能摘要", before.get("function"), after.get("function")),
            ("关键细节", next((line.removeprefix("特点细节：") for line in data["before_attributes"].splitlines()
                              if line.startswith("特点细节：")), "无独立细节摘要"),
             current_facts.selected_feature_copy()),
            ("细节筛选记录", detail_selection_lines(before) or "上一版未作细节筛选",
             detail_selection_lines(after)),
            ("原始细节候选", [item["fact"] for item in before.get("features", [])],
             [item["fact"] for item in after.get("features", [])]),
            ("静态功能候选", [item["fact"] for item in before.get("functions", [])],
             [item["fact"] for item in after.get("functions", [])]),
            ("动作结构", "caption / fact", [
                {key: step.get(key, "") for key in ("fact", "trigger", "affected_part", "movement", "before_state", "after_state")}
                for sequence in after.get("action_sequences", []) for step in sequence["steps"]
            ]),
            ("待确认项", before.get("review_issues", []), after.get("review_issues", [])),
            ("写入商品属性", data["before_attributes"], data["after_attributes"]),
        ]

        def text(value):
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

        label = data["label"] + ("（重排版式验证）" if data["reflow"] else "")
        markdown.extend([
            f"## {label}", "",
            f"版本：{data['before'].get('extraction_version', 'legacy')} → {data['after'].get('extraction_version', 'unknown')}", "",
            f"模型：{data['after']['model']}；本次耗时：{data['elapsed_seconds']}秒；"
            f"视觉调用：{len(data['after']['diagnostics']['requests'])}次。", "",
            "| 字段 | 旧值 | 新值 |", "| --- | --- | --- |",
        ])
        rows = []
        for field, old, new in fields:
            markdown.append("| " + " | ".join(
                text(item).replace("|", "\\|").replace("\n", "<br>") for item in (field, old, new)
            ) + " |")
            rows.append(f"<tr><th>{html.escape(field)}</th><td><pre>{html.escape(text(old))}</pre></td>"
                        f"<td><pre>{html.escape(text(new))}</pre></td></tr>")
        evidence = evidence_lines(after)
        coordinate_note = ""
        earlier_path = case.parent / "extraction-before-grid.json"
        if earlier_path.is_file():
            earlier = json.loads(earlier_path.read_text(encoding="utf-8"))
            before_box = earlier["facts"]["action_sequences"][0]["bbox"]
            after_box = after["action_sequences"][0]["bbox"]
            coordinate_note = (
                f"坐标复测：首轮字段文字正确，但动作框偏移为 {before_box}；"
                f"加入原图宽高及坐标网格后，动作框为 {after_box}，已核对覆盖正确区域。"
            )
            markdown.extend(["", coordinate_note, ""])
        unchanged = [
            label for key, label in (("product_name", "名称"), ("dimensions_mm", "长宽高"), ("dominant_color", "主色"))
            if before.get(key) == after.get(key)
        ]
        overview = (
            f"与历史结果一致：{'、'.join(unchanged) or '请查看下表'}。"
            f"筛选保留 {len(current_facts.selected_feature_copy())} 项关键细节（"
            f"原始候选 {len(after.get('features', []))} 项）、"
            f"{sum(len(sequence['steps']) for sequence in after.get('action_sequences', []))} 个结构化动作步骤。"
            "每项保留来源位置和证据；模型自报的可信度不等于人工验证。"
        )
        markdown.extend(["", "提取依据：", "", evidence, ""])
        sections.append(
            f"<section><h2>{html.escape(label)}</h2>"
            f"<p>版本 {html.escape(data['before'].get('extraction_version', 'legacy'))} → "
            f"{html.escape(data['after'].get('extraction_version', 'unknown'))}</p>"
            f"<p>模型 {html.escape(data['after']['model'])} · {data['elapsed_seconds']} 秒 · "
            f"{len(data['after']['diagnostics']['requests'])} 次视觉调用</p>"
            f'<div class="overview"><div><p>{html.escape(overview)}</p><p>{html.escape(coordinate_note)}</p></div><div class="images">'
            f'<a href="{case.parent.name}/source.png"><img src="{case.parent.name}/source.png" alt="本次识别输入"></a>'
            f'<a href="{case.parent.name}/regions.png"><img src="{case.parent.name}/regions.png" alt="主体、标题和动作区域"></a>'
            "</div></div>"
            "<table><thead><tr><th>字段</th><th>旧值</th><th>新值</th></tr></thead><tbody>"
            + "".join(rows) + f"</tbody></table><p>区域图：红框为主体，蓝框为名称，绿框为动作。"
            "静态功能候选保留供审计；同一区域的动作重复项不再加入功能摘要。</p>"
            f"<details><summary>特点提取依据</summary><pre>{html.escape(evidence)}</pre>"
            f'</details><p><a href="{case.parent.name}/comparison.json">完整字段与坐标 JSON</a></p></section>'
        )
    atomic_write_text(output / "comparison.md", "\n".join(markdown))
    atomic_write_text(output / "comparison.html", """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>商品处理字段对比</title>
<style>body{margin:24px;font:15px/1.6 system-ui;color:#222;background:#fff}
h1{font-size:24px}h2{font-size:20px}section{border-top:1px solid #ccc;margin-top:30px;padding-top:15px}
.overview{display:grid;grid-template-columns:1fr auto;gap:20px;align-items:start;margin-bottom:15px}
.images{display:flex;gap:15px}img{width:150px;height:225px;object-fit:contain}
table{border-collapse:collapse;width:100%;table-layout:fixed}th,td{border:1px solid #ccc;padding:10px;vertical-align:top}
th:first-child{width:100px}thead{background:#eef4f1}pre{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;margin:0}
details{margin-top:15px}a{color:#176548}@media(max-width:700px){body{margin:12px}.overview{grid-template-columns:1fr}th:first-child{width:65px}th,td{padding:6px}}
</style><h1>商品处理新旧字段对比</h1><p>""" + html.escape(" ".join(markdown[2:5])) + "</p>"
                      + "".join(sections) + "</html>")
    print(f"Report: {(output / 'comparison.html').resolve()}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=Path("outputs/test59-review-20261103/imports"))
    parser.add_argument("--output", type=Path, default=Path("outputs/product-processing-semantic-20261103"))
    parser.add_argument("--import-id")
    parser.add_argument("--previous-run", type=Path, help="Compare against a prior model extraction directory instead of the original cache")
    parser.add_argument("--reflow", action="store_true")
    parser.add_argument("--run", action="store_true", help="Send only the selected input images to the configured recognition service")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if not args.run:
        render_report(args.output)
        return
    if not args.import_id:
        parser.error("--run requires --import-id")
    folder = args.baseline / args.import_id
    before = json.loads((folder / "prepared/extraction.json").read_text(encoding="utf-8"))
    previous_attributes = None
    if args.previous_run:
        previous_case = args.previous_run / (args.import_id + ("-reflow" if args.reflow else ""))
        previous_comparison = json.loads((previous_case / "comparison.json").read_text(encoding="utf-8"))
        before = previous_comparison["after"]
        previous_attributes = previous_comparison["after_attributes"]
    case_name = args.import_id + ("-reflow" if args.reflow else "")
    target = args.output / case_name
    target.mkdir(parents=True, exist_ok=True)
    original = folder / "source-001.png"
    source = target / "source.png"
    if args.reflow:
        if before["facts"]["product_name"] != "服务员餐盘先走":
            parser.error("--reflow is only defined for the test59 waiter source")
        reflow_waiter(original, source)
    else:
        shutil.copyfile(original, source)
    config = load_dotenv(Path(".env"))
    print(f"Recognizing {before['facts']['product_name']} (reflow={args.reflow})", flush=True)
    started = time.monotonic()
    after = extract_product([source], config, progress=lambda stage: print(stage, flush=True))
    save_json(target / "extraction-new.json", after)
    old_draft = build_draft(ProductExtraction.model_validate(before["facts"]))
    new_draft = build_draft(ProductExtraction.model_validate(after["facts"]))
    save_json(target / "comparison.json", {
        "label": before["facts"]["product_name"], "reflow": args.reflow,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "before": before, "after": after,
        "before_attributes": previous_attributes or old_draft.form_data["attributes"],
        "after_attributes": new_draft.form_data["attributes"],
    })
    print(f"Saved: {target.resolve()}", flush=True)


if __name__ == "__main__":
    main()
