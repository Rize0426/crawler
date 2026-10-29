"""Listing translation retries configured channels without losing completed fields."""

import json
from unittest import TestCase
from unittest.mock import patch

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.importers.translation import translate_missing_listing_fields


def configuration(**overrides):
    return {
        "AIHUB_BASE_URL": "https://primary.example/v1",
        "AIHUB_API_KEY": "primary-key",
        "AIHUB_TEXT_MODEL": "primary-model",
        "AIHUB_IMAGE_BASE_URL": "https://alternate.example/codex/v1",
        "AIHUB_IMAGE_API_KEY": "alternate-key",
        "AIHUB_TEXT_FALLBACK_MODEL": "fallback-model",
        "AIHUB_TEXT_FALLBACK_API_STYLE": "responses",
        **overrides,
    }


def chat_response(**fields):
    return {
        "id": "chat-result",
        "choices": [{"message": {"content": json.dumps(fields)}}],
    }


def responses_response(**fields):
    return {
        "id": "responses-result",
        "output": [{"type": "message", "content": [{
            "type": "output_text", "text": json.dumps(fields),
        }]}],
    }


def product():
    return ProductDraft(form_data={"title_zh": "兔耳桌面收纳盒"})


class ListingTranslationFallbackTests(TestCase):
    def test_network_failure_uses_responses_fallback_and_records_hosts(self):
        draft = product()
        with patch("app.importers.translation.http_json", side_effect=[
            OSError("Network is unreachable"),
            responses_response(title="Bunny Ear Desktop Organizer"),
        ]) as request:
            draft, audit = translate_missing_listing_fields(draft, configuration())

        self.assertTrue(audit["ok"])
        self.assertEqual(draft.listing.english_title.value, "Bunny Ear Desktop Organizer")
        self.assertEqual(audit["channel"], "alternate_fallback")
        self.assertEqual(audit["api_host"], "alternate.example")
        self.assertEqual(audit["endpoint"], "/codex/v1/responses")
        self.assertEqual(audit["response_id"], "responses-result")
        self.assertEqual([a["ok"] for a in audit["attempts"]], [False, True])
        self.assertEqual(audit["attempts"][0]["api_host"], "primary.example")
        self.assertEqual(audit["attempts"][1]["response_id"], "responses-result")
        self.assertEqual(request.call_args_list[0].args[0], "https://primary.example/v1/chat/completions")
        self.assertEqual(request.call_args_list[1].kwargs["api_key"], "alternate-key")
        self.assertIn("input", request.call_args_list[1].kwargs["payload"])
        self.assertEqual(draft.form_data["title_zh"], "兔耳桌面收纳盒")
        self.assertNotIn("alternate-key", json.dumps(audit))

    def test_primary_success_does_not_call_fallback(self):
        with patch("app.importers.translation.http_json", return_value=chat_response(
            title="Bunny Ear Desktop Organizer",
        )) as request:
            _, audit = translate_missing_listing_fields(product(), configuration())
        request.assert_called_once()
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["api_host"], "primary.example")
        self.assertEqual(audit["endpoint"], "/v1/chat/completions")
        self.assertEqual(audit["channel"], "primary")

    def test_same_channel_fallback_precedes_alternate(self):
        with patch("app.importers.translation.http_json", side_effect=[
            RuntimeError("HTTP 404"),
            chat_response(title="Bunny Ear Desktop Organizer"),
        ]) as request:
            _, audit = translate_missing_listing_fields(product(), configuration(
                AIHUB_TEXT_FALLBACK_MODELS="primary-model, backup-model, backup-model",
            ))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(audit["channel"], "same_channel_fallback")
        self.assertEqual(audit["model"], "backup-model")
        self.assertEqual(audit["api_host"], "primary.example")

    def test_invalid_json_or_chinese_result_uses_fallback(self):
        for response in (
            {"choices": [{"message": {"content": "invalid json"}}]},
            chat_response(title="仍然是中文"),
        ):
            with self.subTest(response=response), patch(
                "app.importers.translation.http_json",
                side_effect=[response, responses_response(title="Bunny Ear Desktop Organizer")],
            ):
                _, audit = translate_missing_listing_fields(product(), configuration())
            self.assertTrue(audit["ok"])
            self.assertEqual([a["ok"] for a in audit["attempts"]], [False, True])

    def test_partial_translation_preserves_successes_and_manual_english(self):
        draft = product()
        draft.form_data.update({
            "bullets_zh": ["可拆结构", "抽屉收纳"],
            "description_zh": "适合桌面整理",
        })
        draft.listing.bullet_points[0] = SourceField(
            value="Manual English bullet", source=FieldSource.MANUAL, confirmed=True,
        )
        with patch("app.importers.translation.http_json", side_effect=[
            chat_response(title="Bunny Ear Desktop Organizer"),
            responses_response(
                title="Replacement Title",
                bullet_points=["Overwrite Manual", "Drawer storage", "Unrequested bullet"],
                description="Designed for desktop organization.",
            ),
        ]) as request:
            draft, audit = translate_missing_listing_fields(draft, configuration())
        self.assertTrue(audit["ok"])
        self.assertEqual(draft.listing.english_title.value, "Bunny Ear Desktop Organizer")
        self.assertEqual(draft.listing.bullet_points[0].value, "Manual English bullet")
        self.assertEqual(draft.listing.bullet_points[1].value, "Drawer storage")
        self.assertIsNone(draft.listing.bullet_points[2].value)
        self.assertEqual(draft.listing.description.value, "Designed for desktop organization.")
        pending = json.loads(request.call_args_list[1].kwargs["payload"]["input"][1]["content"].split("输入：")[1])
        self.assertNotIn("title", pending)
        self.assertEqual(pending["bullet_points"], ["", "抽屉收纳", "", "", ""])
        self.assertEqual(audit["translated_fields"], ["title", "bullet_points", "description"])

    def test_all_failed_channels_keep_source_and_unfilled_fields(self):
        draft = product()
        with patch("app.importers.translation.http_json", side_effect=[
            OSError("primary failed"), OSError("alternate failed"),
        ]):
            draft, audit = translate_missing_listing_fields(draft, configuration())
        self.assertFalse(audit["ok"])
        self.assertEqual(audit["remaining_fields"], ["title"])
        self.assertEqual(audit["error"], "alternate failed")
        self.assertEqual(len(audit["attempts"]), 2)
        self.assertIsNone(draft.listing.english_title.value)
        self.assertEqual(draft.form_data["title_zh"], "兔耳桌面收纳盒")

    def test_explicit_chat_fallback_works_without_primary_configuration(self):
        with patch("app.importers.translation.http_json", return_value=chat_response(
            title="Bunny Ear Desktop Organizer",
        )) as request:
            _, audit = translate_missing_listing_fields(product(), {
                "AIHUB_TEXT_FALLBACK_BASE_URL": "https://backup.example/v1",
                "AIHUB_TEXT_FALLBACK_API_KEY": "backup-key",
                "AIHUB_TEXT_FALLBACK_MODEL": "backup-model",
                "AIHUB_TEXT_FALLBACK_API_STYLE": "chat_completions",
            })
        self.assertTrue(audit["ok"])
        self.assertEqual(request.call_args.args[0], "https://backup.example/v1/chat/completions")
        self.assertEqual(request.call_args.kwargs["api_key"], "backup-key")
        self.assertIn("messages", request.call_args.kwargs["payload"])

    def test_existing_english_skips_all_requests(self):
        draft = product()
        draft.listing.english_title = SourceField(
            value="Manual English Title", source=FieldSource.MANUAL,
        )
        with patch("app.importers.translation.http_json") as request:
            _, audit = translate_missing_listing_fields(draft, configuration())
        request.assert_not_called()
        self.assertFalse(audit["called"])
        self.assertTrue(audit["ok"])
