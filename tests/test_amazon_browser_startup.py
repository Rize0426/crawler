"""Browser cold starts have a bounded retry and durable failure diagnostics."""

from unittest import TestCase
from unittest.mock import Mock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app.product_sources.amazon import collector
from app.product_sources.amazon import cli
from app.product_sources.amazon.risk_guard import AmazonSearchGuard


class AmazonBrowserStartupTests(TestCase):
    def test_last_page_navigation_timeout_is_not_search_completed(self):
        playwright = Mock()
        page = playwright.chromium.launch.return_value.new_context.return_value.new_page.return_value
        page.goto.side_effect = PlaywrightTimeoutError("navigation timed out")
        with patch.object(collector, "sync_playwright") as factory, patch.object(
            collector, "find_chrome", return_value=None,
        ):
            factory.return_value.__enter__.return_value = playwright
            records, audit = collector.collect_amazon(
                queries=["dog"], pages=1, details=0, headed=False, save_html=False, delay_ms=0,
            )
        self.assertEqual(records, [])
        self.assertEqual(audit["stop_reason"], "navigation_failed")

    def test_http_errors_are_not_reported_as_zero_search_results(self):
        for status, title, stop_reason in (
            (503, "Sorry! Something went wrong!", "upstream_http_error"),
            (429, "Too many requests", "upstream_http_error"),
            (200, "Sorry! Something went wrong!", "upstream_error_page"),
            (200, "Robot Check", "access_gate"),
        ):
            with self.subTest(status=status, title=title):
                playwright = Mock()
                page = playwright.chromium.launch.return_value.new_context.return_value.new_page.return_value
                page.goto.return_value.status = status
                page.url = "https://www.amazon.com/s?k=dog"
                page.title.return_value = title
                with patch.object(collector, "sync_playwright") as factory, patch.object(
                    collector, "find_chrome", return_value=None,
                ), patch.object(collector, "parse_search_page") as parse:
                    factory.return_value.__enter__.return_value = playwright
                    records, audit = collector.collect_amazon(
                        queries=["dog", "dog figurine"], pages=2, details=0, headed=False,
                        save_html=False, delay_ms=0,
                    )
                self.assertEqual(records, [])
                self.assertEqual(audit["stop_reason"], stop_reason)
                self.assertEqual(audit["attempted_page_count"], 1)
                self.assertNotEqual(audit["page_audits"][0]["status"], "success")
                self.assertNotIn("no_products", [item["issue"] for item in audit["issues"]])
                parse.assert_not_called()

    def test_upstream_failure_is_audited_without_blocking_original_only_generation(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from uuid import uuid4

        from app.domain.contracts import ImageTextLanguage, IssueLevel
        from app.pipeline import stages
        from app.product_sources import ProductSourceKind

        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed = root / "seed.txt"
            seed.write_text("Dog Cookie Guard", encoding="utf-8")
            context = SimpleNamespace(
                output_dir=root, seed_listing_path=seed, product_source=ProductSourceKind.AMAZON,
                image_text_language=ImageTextLanguage.EN, product_id=uuid4(),
                service_options=SimpleNamespace(offline=False), product_draft_path=None,
            )
            with patch.object(stages, "_run_stage", side_effect=lambda c, _s, fn: fn(c)), patch(
                "app.config.load_dotenv", return_value={},
            ), patch("app.pipeline.retrieval_seed.resolve_retrieval_seed", return_value={
                "core_phrase": "Dog Cookie Guard", "title": "Dog Cookie Guard",
            }), patch("app.pipeline.search.fetch_es_candidates", return_value=[]), patch(
                "app.product_sources.amazon.cli.run_browser_collection", return_value=([], {
                    "returncode": 1, "stop_reason": "upstream_http_error",
                    "page_audits": [{"http_status": 503}],
                }),
            ):
                data, issues = stages.collect_candidates(context)
            self.assertEqual(data["combined_count"], 0)
            failure = next(item for item in issues if item.code == "BROWSER_COLLECTION_FAILED")
            self.assertEqual(failure.level, IssueLevel.WARNING)
            self.assertIn("503", failure.message)

    def test_timeout_retries_and_preserves_executable(self):
        playwright = Mock()
        browser = Mock()
        playwright.chromium.launch.side_effect = [PlaywrightTimeoutError("slow start"), browser]
        attempts = []
        result = collector.launch_browser(
            playwright, headed=False, chrome_path="/custom/chrome", attempts=attempts,
        )
        self.assertIs(result, browser)
        self.assertEqual([item["status"] for item in attempts], ["timeout", "success"])
        self.assertEqual(playwright.chromium.launch.call_count, 2)
        self.assertEqual(playwright.chromium.launch.call_args.kwargs, {
            "headless": True, "timeout": 30000, "executable_path": "/custom/chrome",
        })

    def test_non_timeout_launch_errors_are_not_retried(self):
        playwright = Mock()
        playwright.chromium.launch.side_effect = RuntimeError("executable missing")
        attempts = []
        with self.assertRaisesRegex(RuntimeError, "executable missing"):
            collector.launch_browser(playwright, headed=True, chrome_path=None, attempts=attempts)
        self.assertEqual(playwright.chromium.launch.call_count, 1)
        self.assertEqual(attempts[0]["status"], "failed")

    def test_exhausted_startup_is_checkpointed_without_search(self):
        playwright = Mock()
        playwright.chromium.launch.side_effect = PlaywrightTimeoutError("slow start")
        checkpoint = Mock()
        with patch.object(collector, "sync_playwright") as factory, patch.object(
            collector, "find_chrome", return_value=None,
        ):
            factory.return_value.__enter__.return_value = playwright
            with self.assertRaises(PlaywrightTimeoutError):
                collector.collect_amazon(
                    queries=["dog figurine"], pages=1, details=0, headed=False,
                    save_html=False, delay_ms=0, checkpoint=checkpoint,
                )
        self.assertEqual(playwright.chromium.launch.call_count, 2)
        records, audit = checkpoint.call_args.args
        self.assertEqual(records, [])
        self.assertEqual(audit["stop_reason"], "browser_launch_failed")
        self.assertEqual(audit["attempted_page_count"], 0)
        self.assertEqual(len(audit["browser_launch_attempts"]), 2)
        playwright.chromium.launch.return_value.new_context.assert_not_called()

    def test_subprocess_budget_covers_startup_and_existing_work(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory, patch.object(cli, "AmazonSearchGuard") as guard, patch.object(
            cli.subprocess, "run",
        ) as run:
            guard.return_value.__enter__.return_value.stop_reason = ""
            guard.return_value.__enter__.return_value.status = "active"
            run.return_value = Mock(returncode=0, stdout="", stderr="")
            cli.run_browser_collection(Path(directory), ["dog figurine"])
            self.assertEqual(run.call_args.kwargs["timeout"], 180)
            cli.run_browser_collection(
                Path(directory), [], products_in=Path(directory) / "pool.json", details=1,
            )
            self.assertEqual(run.call_args.kwargs["timeout"], 150)

    def test_search_cooldown_skips_browser_process(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory, patch.object(cli, "AmazonSearchGuard") as guard, patch.object(
            cli.subprocess, "run",
        ) as run:
            guard.return_value.__enter__.return_value.stop_reason = "risk_cooldown_active"
            guard.return_value.__enter__.return_value.cooldown_seconds = 700
            records, audit = cli.run_browser_collection(Path(directory), ["dog"])
        self.assertEqual(records, [])
        self.assertEqual(audit["attempted_page_count"], 0)
        self.assertEqual(audit["cooldown_seconds"], 700)
        run.assert_not_called()

    def test_access_gate_sets_shared_cooldown(self):
        guard = AmazonSearchGuard()
        guard.client = Mock()
        guard.client.ttl.return_value = -2
        audit = {"stop_reason": "access_gate", "page_audits": [{"http_status": 200}]}
        guard.record(audit)
        self.assertEqual(audit["risk_guard"], "cooldown_set")
        guard.client.set.assert_called_once_with("crawler:amazon-search:cooldown", "1", ex=900)

    def test_risk_guard_unavailable_does_not_start_search(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory, patch.object(cli, "AmazonSearchGuard") as guard, patch.object(
            cli.subprocess, "run",
        ) as run:
            guard.return_value.__enter__.return_value.stop_reason = "risk_guard_unavailable"
            guard.return_value.__enter__.return_value.cooldown_seconds = 0
            records, audit = cli.run_browser_collection(Path(directory), ["dog"])
        self.assertEqual(records, [])
        self.assertEqual(audit["stop_reason"], "risk_guard_unavailable")
        run.assert_not_called()
