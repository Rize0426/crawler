"""Provider-reported token counters, without prompts, credentials or guessed prices."""

import json
from pathlib import Path


def usage_counts(value) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"):
        count = value.get(key)
        if type(count) is int and count >= 0:
            result[key] = count
    for key in ("input_tokens_details", "output_tokens_details", "prompt_tokens_details", "completion_tokens_details"):
        details = value.get(key)
        if isinstance(details, dict):
            safe = {name: details[name] for name in (
                "cached_tokens", "reasoning_tokens", "text_tokens", "image_tokens", "audio_tokens",
            ) if type(details.get(name)) is int and details[name] >= 0}
            if safe:
                result[key] = safe
    return result


def summarize_usage(root: Path) -> dict:
    groups = {}
    invalid_lines = 0
    for path in root.rglob("*diagnostics.jsonl"):
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    invalid_lines += 1
                    continue
                if not isinstance(record, dict) or record.get("event") != "phase_finished" or record.get("phase") != "http_request":
                    continue
                key = (str(record.get("api_host") or ""), str(record.get("model") or ""))
                summary = groups.setdefault(key, {
                    "api_host": key[0], "model": key[1], "requests": 0, "failed_requests": 0,
                    "usage_reported": 0, "input_tokens": 0, "output_tokens": 0,
                    "total_tokens": 0, "cached_input_tokens": 0,
                })
                summary["requests"] += 1
                summary["failed_requests"] += record.get("outcome") == "failed"
                counts = usage_counts(record.get("usage"))
                if not counts:
                    continue
                summary["usage_reported"] += 1
                input_tokens = counts.get("input_tokens", counts.get("prompt_tokens", 0))
                output_tokens = counts.get("output_tokens", counts.get("completion_tokens", 0))
                summary["input_tokens"] += input_tokens
                summary["output_tokens"] += output_tokens
                summary["total_tokens"] += counts.get("total_tokens", input_tokens + output_tokens)
                details = counts.get("input_tokens_details", counts.get("prompt_tokens_details", {}))
                summary["cached_input_tokens"] += details.get("cached_tokens", 0)
    return {"models": [groups[key] for key in sorted(groups)], "invalid_lines": invalid_lines}
