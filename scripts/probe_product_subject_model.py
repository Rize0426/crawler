"""Test the product-processing API with the production subject-review logic."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api_model_probe import error_excerpt, request_json
from app.config import load_dotenv
from app.vision import generated_subject as review


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--check-responses", action="store_true")
    parser.add_argument("--production-path", action="store_true",
                        help="Use the configured review connection and HTTP client without transport patches")
    args = parser.parse_args()
    env_path = ROOT / ".env"
    env_hash = hashlib.sha256(env_path.read_bytes()).hexdigest()
    config = load_dotenv(env_path)
    if args.production_path and config.get("AIHUB_SUBJECT_REVIEW_PROVIDER") != "product_processing":
        raise SystemExit("Production-path probe requires the product_processing subject-review provider")
    base = config.get("AIHUB_PRODUCT_PROCESSING_BASE_URL", "").strip().rstrip("/")
    key = config.get("AIHUB_PRODUCT_PROCESSING_API_KEY", "").strip()
    model = config.get("AIHUB_PRODUCT_PROCESSING_MODEL", "").strip() or "gpt-5.6-terra"
    if not base or not key:
        raise SystemExit("Dedicated product-processing URL and key are required")
    style = config.get("AIHUB_PRODUCT_PROCESSING_API_STYLE", "").strip().lower()
    style = style or ("chat_completions" if base.endswith("/chat/completions") else "responses")
    if style not in {"chat_completions", "responses"}:
        raise SystemExit("Unsupported product-processing API style")
    root_url = base
    for suffix in ("/chat/completions", "/responses"):
        if base.endswith(suffix):
            expected = "/chat/completions" if style == "chat_completions" else "/responses"
            if suffix != expected:
                raise SystemExit("Configured endpoint conflicts with product-processing API style")
            root_url = base[:-len(suffix)]
            break
    endpoint = root_url + ("/chat/completions" if style == "chat_completions" else "/responses")
    parsed_url = urlsplit(endpoint)
    safe_endpoint = urlunsplit((parsed_url.scheme, parsed_url.netloc.split("@")[-1], parsed_url.path, "", ""))
    out = ROOT / (args.out_dir or f"output/product-subject-probe-{datetime.now():%Y%m%d-%H%M%S}")
    out.mkdir(parents=True, exist_ok=False)
    samples_root = ROOT / "outputs/test59-review-20261103"
    product_ids = (
        "8eccd9c0-4295-4414-880f-a10cc2e839fb",
        "7c96c5ea-b66e-48b7-8900-0932e201e109",
    )
    samples = []
    for product_id in product_ids:
        product_dir = samples_root / "pipeline/products" / product_id
        old_audit = json.loads((product_dir / "audits/product-subject-review.1.json").read_text(encoding="utf-8"))
        original = product_dir / "audits/subject-review-original.jpg"
        generated = {slot: product_dir / "images" / f"{slot}.jpg" for slot in review.DETAIL_SUBJECT_SLOTS}
        actions = [product_dir / "audits/subject-review-actions.jpg"]
        samples.append((original, generated, actions, old_audit))
    a, b = samples
    mixed = dict(a[1])
    mixed[review.DETAIL_SUBJECT_SLOTS[1]] = b[1][review.DETAIL_SUBJECT_SLOTS[1]]
    pass_expected = {slot: "pass" for slot in review.DETAIL_SUBJECT_SLOTS}
    mixed_expected = dict(pass_expected)
    mixed_expected[review.DETAIL_SUBJECT_SLOTS[1]] = "fail"
    cases = [
        ("positive_service_figure", a[0], a[1], a[2], pass_expected),
        ("positive_courier_figure", b[0], b[1], b[2], pass_expected),
        ("negative_different_product", a[0], b[1], a[2], {slot: "fail" for slot in review.DETAIL_SUBJECT_SLOTS}),
        ("mixed_wrong_closeup", a[0], mixed, a[2], mixed_expected),
    ]
    missing = [str(p) for _, original, images, actions, _ in cases for p in [original, *images.values(), *actions] if not p.is_file()]
    if missing:
        raise SystemExit(f"Missing sample files: {missing}")
    results = []
    captured_payloads = []
    test_config = dict(config)
    test_config.update({
        "AIHUB_VISION_PRIMARY_MODEL": model,
        "AIHUB_VISION_FALLBACK_MODEL": model,
        "AIHUB_VISION_RETRIES": "0",
        "AIHUB_VISION_TIMEOUT": str(args.timeout),
    })
    if not args.production_path:
        test_config["AIHUB_SUBJECT_REVIEW_PROVIDER"] = "vision"
    for name, original, images, actions, expected in cases:
        print(json.dumps({"event": "case_started", "case": name, "model": model, "api_style": style}), flush=True)
        case_dir = out / name
        requests = []

        def relay(_url: str, *, payload: dict, **_kwargs) -> dict:
            captured_payloads.append(payload)
            wire = payload
            if style == "chat_completions":
                messages = []
                for message in payload["input"]:
                    content = []
                    for item in message["content"]:
                        if item["type"] == "input_text":
                            content.append({"type": "text", "text": item["text"]})
                            save(case_dir / "prompt.json", {"prompt": item["text"]})
                        else:
                            content.append({"type": "image_url", "image_url": {
                                "url": item["image_url"], "detail": item["detail"],
                            }})
                    messages.append({"role": message["role"], "content": content})
                wire = {"model": payload["model"], "messages": messages}
            status, body, headers, ms = request_json(endpoint, key, wire, args.timeout)
            save(case_dir / "response.json", body)
            requests.append({"http_status": status, "latency_ms": ms,
                             "response_id": body.get("id"), "returned_model": body.get("model"),
                             "usage": body.get("usage"),
                             "error": "" if status == 200 else error_excerpt(body).replace(key, "[REDACTED]")})
            if status != 200:
                raise RuntimeError(f"Product-processing HTTP status {status}")
            return body

        started = time.monotonic()
        try:
            with ExitStack() as stack:
                if not args.production_path:
                    stack.enter_context(patch.object(review, "image_api_connection", return_value=(root_url, key)))
                    stack.enter_context(patch.object(review, "vision_request_slot", side_effect=lambda *_args, **_kwargs: nullcontext()))
                    stack.enter_context(patch.object(review, "http_json", side_effect=relay))
                audit = review.review_generated_product_subjects(
                    original_image=original, generated_images=images, reference_images=[],
                    action_reference_images=actions, config=test_config,
                    destination=case_dir / "audit.json",
                )
            decisions = {slot: item["decision"] for slot, item in audit["slots"].items()}
            item = {"case": name, "schema_valid": True, "expected": expected, "actual": decisions,
                    "matches_expected": decisions == expected,
                    "provider": audit.get("provider"), "api_style": audit.get("api_style"),
                    "attempts": audit.get("attempts", []),
                    "confidences": {slot: entry["confidence"] for slot, entry in audit["slots"].items()},
                    "reasons": {slot: entry["reason"] for slot, entry in audit["slots"].items()}}
        except Exception as error:
            item = {"case": name, "schema_valid": False, "matches_expected": False,
                    "error": str(error).replace(key, "[REDACTED]"), "expected": expected}
        item["requests"] = requests
        item["duration_seconds"] = round(time.monotonic() - started, 3)
        results.append(item)
        save(out / "results.json", {"model": model, "api_style": style, "endpoint": safe_endpoint, "cases": results})
        print(json.dumps({"event": "case_finished", **item}, ensure_ascii=True), flush=True)
        if requests and requests[-1]["http_status"] in {0, 401, 403, 404}:
            break
    compatibility = None
    if args.check_responses and style != "responses" and captured_payloads:
        print(json.dumps({"event": "responses_compatibility_started"}), flush=True)
        status, body, _, ms = request_json(root_url + "/responses", key, captured_payloads[0], args.timeout)
        save(out / "responses-compatibility-response.json", body)
        compatibility = {"http_status": status, "latency_ms": ms, "schema_valid": False,
                         "error": "" if status == 200 else error_excerpt(body).replace(key, "[REDACTED]")}
        if status == 200:
            try:
                audit = review._normalize_product_review(review._json_object(review._response_text(body)), model, body, require_state_evidence=True)
                compatibility.update(schema_valid=True, decisions={slot: item["decision"] for slot, item in audit["slots"].items()})
                save(out / "responses-compatibility-audit.json", audit)
            except Exception as error:
                compatibility["error"] = str(error).replace(key, "[REDACTED]")
        print(json.dumps({"event": "responses_compatibility_finished", **compatibility}, ensure_ascii=True), flush=True)
    unchanged = hashlib.sha256(env_path.read_bytes()).hexdigest() == env_hash
    success = len(results) == len(cases) and all(item["matches_expected"] for item in results)
    summary = {"model": model, "api_style": style, "endpoint": safe_endpoint,
               "production_path": args.production_path,
               "env_unchanged": unchanged, "cases": results, "responses_compatibility": compatibility,
               "all_controls_passed": success, "out_dir": str(out)}
    save(out / "results.json", summary)
    print(json.dumps({"event": "probe_finished", "all_controls_passed": success,
                      "env_unchanged": unchanged, "out_dir": str(out)}, ensure_ascii=True), flush=True)
    return 0 if success and unchanged else 1


if __name__ == "__main__":
    raise SystemExit(main())
