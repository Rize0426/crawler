"""Mechanically rename local model configuration without exposing credentials."""

from __future__ import annotations

import argparse
from pathlib import Path

from app.config import MODEL_ENV_ALIASES


def normalize_lines(text: str) -> str:
    values = {}
    other_lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if line in {
            "# Product understanding, publication, retrieval and review", "# Image generation",
            "# Storage, collection and other existing settings", "# Existing notes",
        }:
            continue
        if not line or line.startswith("#"):
            other_lines.append(raw)
        elif line == "OSS_OBJ":
            continue
        elif "=" not in line:
            raise ValueError("Invalid environment assignment; configuration was not written")
        else:
            name, value = line.split("=", 1)
            name = name.strip()
            if name in values:
                raise ValueError(f"Duplicate key {name}; configuration was not written")
            values[name] = value.strip()
    for canonical, legacy in MODEL_ENV_ALIASES.items():
        if legacy not in values:
            continue
        if canonical in values and values[canonical] != values[legacy]:
            raise ValueError(f"Conflicting {canonical}/{legacy}; configuration was not written")
        values[canonical] = values.pop(legacy)

    def root(url: str) -> str:
        url = url.strip("'\"").rstrip("/")
        for suffix in ("/chat/completions", "/responses"):
            if url.endswith(suffix):
                return url[:-len(suffix)]
        return url

    for legacy, canonical in (
        ("AIHUB_BASE_URL", "PRODUCT_AI_BASE_URL"), ("AIHUB_API_KEY", "PRODUCT_AI_API_KEY"),
        ("AIHUB_TEXT_MODEL", "PRODUCT_AI_MODEL"),
    ):
        if legacy not in values:
            continue
        same = (root(values[legacy]) == root(values.get(canonical, ""))) if legacy.endswith("BASE_URL") else (
            values[legacy].strip("'\"") == values.get(canonical, "").strip("'\""))
        if same or not values[legacy]:
            del values[legacy]
    for name in ("AIHUB_LIGHT_TEXT_MODEL", "AIHUB_TEXT_FALLBACK_MODELS"):
        if not values.get(name):
            values.pop(name, None)
    # These configured models are obsolete only in the enabled unified workflow.
    if values.get("PRODUCT_PREPARATION_ENABLED", "").lower() == "true":
        values.pop("AIHUB_VISION_PRIMARY_MODEL", None)
        values.pop("AIHUB_VISION_FALLBACK_MODEL", None)
    groups = (
        ("Product understanding, publication, retrieval and review",
         ("PRODUCT_AI_BASE_URL", "PRODUCT_AI_API_KEY", "PRODUCT_AI_MODEL", "PRODUCT_AI_API_STYLE",
          "PRODUCT_PREPARATION_ENABLED", "SUBJECT_REVIEW_PROVIDER", "REFERENCE_REVIEW_PROVIDER",
          "EXTERNAL_REFERENCES_ENABLED")),
        ("Image generation",
         ("IMAGE_AI_BASE_URL", "IMAGE_AI_API_KEY", "IMAGE_AI_MODEL", "IMAGE_AI_FALLBACK_MODEL",
          "IMAGE_AI_QUALITY", "IMAGE_AI_TIMEOUT", "IMAGE_AI_RETRIES",
          "IMAGE_GENERATION_CONCURRENCY", "IMAGE_WORKER_CONCURRENCY",
          "IMAGE_CIRCUIT_FAILURE_THRESHOLD", "IMAGE_CIRCUIT_COOLDOWN_SECONDS")),
    )
    result = []
    for label, names in groups:
        result.append("# " + label)
        for name in names:
            if name in values:
                result.append(f"{name}={values.pop(name)}")
        result.append("")
    result.append("# Storage, collection and other existing settings")
    result.extend(f"{name}={value}" for name, value in values.items())
    comments = [line for line in other_lines if line.strip()]
    if comments:
        result.extend(["", "# Existing notes", *comments])
    return "\n".join(result).rstrip() + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    original = args.path.read_text(encoding="utf-8-sig")
    updated = normalize_lines(original)
    if args.write and updated != original:
        args.path.write_text(updated, encoding="utf-8", newline="\n")
    print("Environment configuration normalized." if args.write else "Environment configuration validated.")


if __name__ == "__main__":
    main()
