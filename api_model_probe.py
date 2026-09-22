"""Probe only the text and image models currently configured in .env."""

from __future__ import annotations

import argparse
import base64
import json
import re
import time
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pathlib import Path

from app.config import load_dotenv
from app.paths import ROOT


def request_json(url: str, api_key: str, payload: dict[str, Any] | None = None, timeout: int = 180) -> tuple[int, dict[str, Any], dict[str, str], int]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
    }
    body = None
    method = "GET"
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(payload).encode("utf-8")
        method = "POST"
    started = time.monotonic()
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return response.status, json.loads(raw), dict(response.headers.items()), int((time.monotonic() - started) * 1000)
    except HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = {"error": raw[:1200]}
        return error.code, value, dict(error.headers.items()), int((time.monotonic() - started) * 1000)
    except (URLError, TimeoutError, OSError) as error:
        return 0, {"error": str(error)}, {}, int((time.monotonic() - started) * 1000)


def error_excerpt(body: dict[str, Any]) -> str:
    error = body.get("error", body)
    if isinstance(error, dict):
        error = error.get("message") or error.get("code") or json.dumps(error, ensure_ascii=False)
    return str(error)[:500]


def save_image_result(body: dict[str, Any], destination: Path) -> bool:
    encoded = ""
    for item in body.get("output", []):
        if item.get("type") == "image_generation_call" and item.get("result"):
            encoded = item["result"]
            break
    if not encoded:
        data = body.get("data") or []
        if data and isinstance(data[0], dict):
            encoded = data[0].get("b64_json", "")
    if not encoded:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(base64.b64decode(encoded, validate=True))
    return True


def response_summary(body: dict[str, Any]) -> dict[str, Any]:
    """Return diagnostic structure without exposing base64 image data or signed URLs."""

    output = body.get("output") or []
    text_parts: list[str] = []
    for item in output:
        for content in item.get("content") or []:
            text_value = content.get("text")
            if text_value:
                text_parts.append(str(text_value))
    data = body.get("data") or []
    return {
        "response_id": body.get("id"),
        "model": body.get("model"),
        "status_value": body.get("status"),
        "top_level_keys": sorted(body.keys()),
        "output_types": [item.get("type") for item in output],
        "output_text": " ".join(text_parts)[:500],
        "data_count": len(data),
        "has_b64_json": any(bool(item.get("b64_json")) for item in data if isinstance(item, dict)),
        "has_url": any(bool(item.get("url")) for item in data if isinstance(item, dict)),
    }


def safe_name(model: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", model)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--out-dir", default="")
    args = parser.parse_args()
    config = load_dotenv(ROOT / ".env")
    text_base = config.get("AIHUB_BASE_URL", "").rstrip("/")
    text_key = config.get("AIHUB_API_KEY", "")
    image_base = config.get("AIHUB_IMAGE_BASE_URL", text_base).rstrip("/")
    image_key = config.get("AIHUB_IMAGE_API_KEY", text_key)
    if not text_base or not text_key:
        raise SystemExit("AIHUB_BASE_URL or AIHUB_API_KEY is missing")
    if not image_base or not image_key:
        raise SystemExit("AIHUB_IMAGE_BASE_URL or AIHUB_IMAGE_API_KEY is missing")
    started = datetime.now().astimezone()
    out_dir = ROOT / (args.out_dir or f"output/api-probe-{started:%Y%m%d-%H%M%S}")
    out_dir.mkdir(parents=True, exist_ok=False)
    text_model_status, text_model_body, _, text_model_ms = request_json(
        f"{text_base}/models", text_key, timeout=args.timeout
    )
    text_models = [str(item.get("id")) for item in text_model_body.get("data", []) if item.get("id")]
    image_model_status, image_model_body, _, image_model_ms = request_json(
        f"{image_base}/models", image_key, timeout=args.timeout
    )
    image_models = [str(item.get("id")) for item in image_model_body.get("data", []) if item.get("id")]
    text_model = config.get("AIHUB_TEXT_MODEL", "")
    image_model = config.get("AIHUB_IMAGE_MODEL", "")
    text_status, text_body, text_headers, text_ms = request_json(
        f"{text_base}/chat/completions", text_key,
        {"model": text_model, "messages": [{"role": "user", "content": "Reply with exactly OK"}], "temperature": 0, "max_tokens": 8}, args.timeout,
    )
    response_status, response_body, _, response_ms = request_json(
        f"{image_base}/responses", image_key,
        {
            "model": text_model,
            "input": "Create a simple product test image on a plain white background. No text or logo.",
            "tools": [{"type": "image_generation", "model": image_model, "action": "generate", "quality": "low", "size": "1024x1024"}],
        }, args.timeout,
    )
    response_path = out_dir / "images" / f"{safe_name(image_model)}-responses.png"
    response_saved = response_status == 200 and save_image_result(response_body, response_path)
    images_status, images_body, _, images_ms = request_json(
        f"{image_base}/images/generations", image_key,
        {
            "model": image_model,
            "prompt": "Create a simple product test image on a plain white background. No text or logo.",
            "quality": "low",
            "size": "1024x1024",
            "response_format": "b64_json",
        }, args.timeout,
    )
    images_path = out_dir / "images" / f"{safe_name(image_model)}-images.png"
    images_saved = images_status == 200 and save_image_result(images_body, images_path)
    images_summary = response_summary(images_body)
    images_available = images_saved or images_summary["has_url"]
    results = {
        "text": {"model": text_model, "advertised": text_model in text_models, "ok": text_status == 200, "status": text_status, "latency_ms": text_ms, "reply": str((((text_body.get("choices") or [{}])[0].get("message") or {}).get("content") or ""))[:100], "error": "" if text_status == 200 else error_excerpt(text_body), "retry_after": text_headers.get("Retry-After", "")},
        "image": {
            "orchestrator_model": text_model,
            "image_model": image_model,
            "advertised": image_model in image_models,
            "responses_api": {"ok": response_saved, "status": response_status, "latency_ms": response_ms, "saved": str(response_path.resolve()) if response_saved else "", "error": "" if response_saved else (error_excerpt(response_body) if response_status != 200 else "No image payload in successful response"), "summary": response_summary(response_body)},
            "images_api": {"ok": images_available, "status": images_status, "latency_ms": images_ms, "saved": str(images_path.resolve()) if images_saved else "", "error": "" if images_available else error_excerpt(images_body), "summary": images_summary},
        },
    }
    print(json.dumps(results, ensure_ascii=False), flush=True)
    report = {
        "started_at": started.isoformat(), "finished_at": datetime.now().astimezone().isoformat(),
        "text_models_endpoint": {"status": text_model_status, "latency_ms": text_model_ms, "count": len(text_models), "error": "" if text_model_status == 200 else error_excerpt(text_model_body)},
        "image_models_endpoint": {"status": image_model_status, "latency_ms": image_model_ms, "count": len(image_models), "error": "" if image_model_status == 200 else error_excerpt(image_model_body)},
        "configured_text_model": text_model, "configured_image_model": image_model, "results": results,
    }
    (out_dir / "api_model_probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"out_dir": str(out_dir.resolve()), "text_advertised_models": len(text_models), "image_advertised_models": len(image_models), "text_ok": text_status == 200, "responses_image_ok": response_saved, "images_api_ok": images_available}, ensure_ascii=False), flush=True)
    return 0 if text_status == 200 and (response_saved or images_available) else 1


if __name__ == "__main__":
    raise SystemExit(main())
