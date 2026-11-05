"""Translation recovery, per-call evidence and manual retry boundaries."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from app.api import product_routes
from app.api.schemas import ProductPatch
from app.domain.contracts import ProductDraft
from app.export.crossborder import KEY, adapt_crossborder_copy, copy_fields
from app.http_client import HttpRequestError
from tests import test_web_contracts as contracts


CONFIG = {"AIHUB_BASE_URL": "https://translation.test/v1", "AIHUB_API_KEY": "private-key", "AIHUB_TEXT_MODEL": "primary"}


def source_draft():
    draft = ProductDraft()
    draft.title.value = "按压摆件"
    draft.main_image_title.value = "摆件"
    draft.main_image_subtitle.value = "按压动作"
    draft.form_data["attributes"] = "按下按钮抬起盖子"
    return draft


def response_for(draft):
    fields = {key: value for key, value in copy_fields(draft).items() if value.strip()}
    fields.update(title="Button Figure", main_image_title="Button Figure", main_image_subtitle="Moving Cover",
                  attributes="Press the button to lift the cover.")
    return {"id": "translation-response", "output_text": json.dumps(fields)}


class TranslationTests(TestCase):
    def test_validation_retry_corrects_full_response_and_logs_all_calls(self):
        with TemporaryDirectory() as directory:
            draft = source_draft()
            draft.batch_id = uuid4()
            original = copy_fields(draft)
            invalid = {"output_text": '{"title":"Best seller"}'}
            with patch("app.export.crossborder.get_settings", return_value=SimpleNamespace(storage_root=Path(directory))), patch(
                "app.export.crossborder.http_json", side_effect=[invalid, response_for(draft)],
            ) as request, patch("app.export.crossborder.time.sleep") as sleep:
                translated, audit = adapt_crossborder_copy(draft, CONFIG)
            self.assertTrue(audit["ok"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(sleep.call_args.args, (1,))
            prompt = request.call_args_list[0].kwargs["payload"]["messages"][1]["content"]
            for requirement in ("medical/therapeutic", "certification claims", "third-party trademark", "Screen for these application rules"):
                self.assertIn(requirement, prompt)
            correction = request.call_args_list[1].kwargs["payload"]["messages"][-1]["content"]
            self.assertIn("title:", correction)
            self.assertIn("attributes:", correction)
            populated = {key: value for key, value in original.items() if value.strip()}
            self.assertEqual(translated.form_data["_crossborder_source_copy"], populated)
            self.assertEqual(translated.title.value, "Button Figure")
            trace = Path(audit["diagnostics_path"])
            records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sum(item["event"] == "translation_attempt_finished" for item in records), 2)
            self.assertNotIn("private-key", trace.read_text(encoding="utf-8"))
            for attempt in audit["attempts"]:
                artifact = json.loads((trace.parent / attempt["artifact"]).read_text(encoding="utf-8"))
                self.assertEqual(artifact["source"], populated)
                self.assertIn("request", artifact)
                self.assertIn("response", artifact)
                self.assertNotIn("private-key", json.dumps(artifact))
            self.assertTrue(audit["attempts"][0]["validation_errors"])
            self.assertTrue(audit["attempts"][1]["ok"])

    def test_exhaustion_preserves_chinese_and_manual_retry_can_succeed(self):
        draft = source_draft()
        original = copy_fields(draft)
        with patch("app.export.crossborder.http_json", return_value={"output_text": '{"title":"Partial English"}'}) as request, patch(
            "app.export.crossborder.time.sleep",
        ):
            failed, audit = adapt_crossborder_copy(draft, CONFIG)
        self.assertEqual(request.call_count, 3)
        self.assertFalse(audit["ok"])
        self.assertEqual(copy_fields(failed), original)
        self.assertIn("attributes", audit["remaining_fields"])
        self.assertTrue(failed.form_data["_crossborder_copy_error"])
        with patch("app.export.crossborder.http_json", return_value=response_for(draft)) as request:
            recovered, audit = adapt_crossborder_copy(failed, CONFIG, force=True)
            self.assertTrue(audit["ok"])
            self.assertNotIn("_crossborder_copy_error", recovered.form_data)
            self.assertEqual(recovered.form_data["_crossborder_source_copy"], {key: value for key, value in original.items() if value.strip()})
            self.assertTrue(adapt_crossborder_copy(recovered, CONFIG)[1]["reused"])
            self.assertEqual(request.call_count, 1)
            self.assertTrue(adapt_crossborder_copy(recovered, CONFIG, force=True)[1]["ok"])
            self.assertEqual(request.call_count, 2)

    def test_transient_errors_retry_but_config_errors_do_not_repeat(self):
        for status, count in ((None, 3), (429, 3), (503, 3), (401, 1), (404, 1)):
            with self.subTest(status=status), patch("app.export.crossborder.http_json", side_effect=HttpRequestError(
                "private upstream body", status_code=status,
            )) as request, patch("app.export.crossborder.time.sleep"):
                draft = source_draft()
                original = copy_fields(draft)
                _, audit = adapt_crossborder_copy(draft, CONFIG)
                self.assertEqual(request.call_count, count)
                self.assertEqual(copy_fields(draft), original)
                self.assertNotIn("private upstream body", json.dumps(audit))

    def test_configured_fallback_is_used_and_success_stops(self):
        draft = source_draft()
        config = {**CONFIG, "AIHUB_TEXT_FALLBACK_MODELS": "fallback"}
        with patch("app.export.crossborder.http_json", side_effect=[
            HttpRequestError("auth rejected", status_code=401), response_for(draft),
        ]) as request:
            _, audit = adapt_crossborder_copy(draft, config)
        self.assertTrue(audit["ok"])
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list], ["primary", "fallback"])

    def test_alternate_responses_route_and_raw_error_artifact_exclude_credentials(self):
        with TemporaryDirectory() as directory:
            draft = source_draft()
            draft.batch_id = uuid4()
            config = {
                **CONFIG, "AIHUB_TEXT_FALLBACK_BASE_URL": "https://alternate.test/v1",
                "AIHUB_TEXT_FALLBACK_API_KEY": "private-alternate",
                "AIHUB_TEXT_FALLBACK_MODEL": "backup", "AIHUB_TEXT_FALLBACK_API_STYLE": "responses",
            }
            with patch("app.export.crossborder.get_settings", return_value=SimpleNamespace(storage_root=Path(directory))), patch(
                "app.export.crossborder.http_json", side_effect=[
                    HttpRequestError("HTTP 401: private-key rejected", status_code=401), response_for(draft),
                ],
            ) as request:
                _, audit = adapt_crossborder_copy(draft, config)
            self.assertTrue(audit["ok"])
            self.assertEqual(request.call_args.args[0], "https://alternate.test/v1/responses")
            self.assertIn("input", request.call_args.kwargs["payload"])
            trace = Path(audit["diagnostics_path"])
            for artifact in trace.parent.glob("translation-attempt-*.json"):
                text = artifact.read_text(encoding="utf-8")
                self.assertNotIn("private-key", text)
                self.assertNotIn("private-alternate", text)

    def test_missing_config_and_blank_translation_preserve_original(self):
        draft = source_draft()
        original = copy_fields(draft)
        _, audit = adapt_crossborder_copy(draft, {})
        self.assertFalse(audit["ok"])
        self.assertEqual(audit["attempts"], [])
        self.assertEqual(copy_fields(draft), original)
        response = response_for(draft)
        parsed = json.loads(response["output_text"])
        parsed["attributes"] = ""
        with patch("app.export.crossborder.http_json", return_value={"output_text": json.dumps(parsed)}), patch(
            "app.export.crossborder.time.sleep",
        ):
            _, audit = adapt_crossborder_copy(draft, CONFIG)
        self.assertFalse(audit["ok"])
        self.assertEqual(copy_fields(draft), original)


class ManualTranslationApiTests(TestCase):
    def state(self, **kwargs):
        batch, record, draft, db = contracts.BatchFormRunTests().make_state(**kwargs)
        batch.template_key = KEY
        draft.form_data["publication_template"] = KEY
        draft.form_data["attributes"] = "中文属性"
        draft.title.value = "中文标题"
        record.draft = draft.model_dump(mode="json")
        return batch, record, draft, db

    def test_retry_uses_current_form_and_persists_failed_translation(self):
        with TemporaryDirectory() as directory:
            _, record, draft, db = self.state()
            draft.form_data["attributes"] = "修改后的中文属性"
            with patch("app.export.crossborder.get_settings", return_value=SimpleNamespace(storage_root=Path(directory))), patch(
                "app.config.load_dotenv", return_value=CONFIG,
            ), patch("app.export.crossborder.http_json", side_effect=HttpRequestError("not found", status_code=404)) as request, patch.object(
                product_routes, "sync_product_children",
            ):
                result = product_routes.retranslate_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
            request.assert_called_once()
            self.assertTrue(db.committed)
            self.assertEqual(result.version, 2)
            self.assertEqual(result.title.value, "中文标题")
            self.assertEqual(result.form_data["attributes"], "修改后的中文属性")
            self.assertFalse(record.draft["form_data"]["_publication_copy_audit"]["ok"])
            self.assertTrue(Path(result.form_data["_publication_copy_audit"]["diagnostics_path"]).is_file())

    def test_retry_obeys_version_lock_template_and_active_state(self):
        for options, version, template, status in (
            ({}, 2, KEY, 409),
            ({"batch_status": "running"}, 1, KEY, 409),
            ({"product_status": "generating_images"}, 1, KEY, 409),
            ({}, 1, "douyin-miaoshou-v1", 422),
        ):
            with self.subTest(options=options, template=template):
                batch, record, draft, db = self.state(**options)
                batch.template_key = template
                original = json.dumps(record.draft)
                with patch("app.export.crossborder.http_json") as request, self.assertRaises(HTTPException) as caught:
                    product_routes.retranslate_product(record.id, ProductPatch(version=version, draft=draft), db, "test-user")
                self.assertEqual(caught.exception.status_code, status)
                request.assert_not_called()
                self.assertEqual(json.dumps(record.draft), original)
                self.assertFalse(db.committed)
