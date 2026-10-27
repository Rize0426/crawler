"""Create production-renderer proofs without accessing models or the database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from PIL import Image

from app.generation.images import generate_local_product_main_image


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("output/product-processing-check/white-main.jpg"))
    parser.add_argument("--output", type=Path, default=Path("resources/main-image-templates/orange-frame-v1/production-tests"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    fields = {
        "main_image_subtitle": "创意按压摆件", "material": "PLA",
        "component_colors": ["奶茶棕", "奶油白", "番茄红", "深咖"],
        "dimensions_mm": [86, 66, 72],
    }
    results = []
    comparison = Image.new("RGB", (480 * 3, 480), "white")
    for index, title in enumerate(("河狸盖个章", "河狸先盖个章", "河狸先来盖个章")):
        output = args.output / f"title-{len(title)}-480.jpg"
        result = generate_local_product_main_image(
            output, args.source, slot="00_product_main_text",
            template_fields={**fields, "main_image_title": title},
        )
        if not result.get("ok"):
            raise RuntimeError(result)
        results.append(result)
        with Image.open(output) as image:
            comparison.paste(image, (index * 480, 0))
    comparison.save(args.output / "comparison-480.png")
    (args.output / "report.json").write_text(json.dumps({
        "source": str(args.source.resolve()), "all_values_are_layout_examples": True,
        "network_requests": 0, "results": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Production proofs saved: {args.output.resolve()}")


if __name__ == "__main__":
    main()
