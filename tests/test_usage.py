import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.usage import summarize_usage, usage_counts


class UsageTests(TestCase):
    def test_usage_accepts_only_known_nonnegative_integer_counters(self):
        self.assertEqual(usage_counts({
            "input_tokens": 5, "output_tokens": -1, "total_tokens": True, "prompt": "private",
            "input_tokens_details": {"cached_tokens": 2, "image_tokens": 3, "private": "secret"},
        }), {"input_tokens": 5, "input_tokens_details": {"cached_tokens": 2, "image_tokens": 3}})
        self.assertEqual(usage_counts(None), {})

    def test_summary_counts_actual_requests_and_missing_usage_without_double_counting_phases(self):
        base = {"event": "phase_finished", "phase": "http_request", "api_host": "example.test", "model": "model"}
        records = [
            {**base, "usage": {"prompt_tokens": 8, "completion_tokens": 2,
                              "prompt_tokens_details": {"cached_tokens": 4}}},
            {**base, "usage": {"input_tokens": 6, "output_tokens": 3, "total_tokens": 9}},
            {**base, "outcome": "failed"},
            {**base, "phase": "http_read"},
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pipeline-diagnostics.jsonl").write_text(
                "\n".join(json.dumps(item) for item in records) + "\n{partial", encoding="utf-8",
            )
            report = summarize_usage(root)
        self.assertEqual(report["invalid_lines"], 1)
        self.assertEqual(report["models"], [{
            "api_host": "example.test", "model": "model", "requests": 3, "failed_requests": 1,
            "usage_reported": 2, "input_tokens": 14, "output_tokens": 5, "total_tokens": 19,
            "cached_input_tokens": 4,
        }])
