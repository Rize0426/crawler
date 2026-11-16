"""网页化计划 01-03 的契约、状态机、隔离和导入安全测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from pathlib import Path

from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

from app.api.main import app
from app.api.validation import validate_product, validate_products
from app.domain.contracts import AssetRole, Batch, InputAsset, ProductDraft, ProductStatus, SkuDraft, ValidationIssue
from app.domain.state_machine import ensure_product_transition
from app.export.copy_adapter import adapt_listing_for_template
from app.export.templates import get_platform_template
from app.importers import (
    apply_vision_form_data, import_loose_files, import_txt, import_zip, import_zips,
    translate_missing_listing_fields,
)
from app.importers.service import import_content_sha256
from app.importers.vision import _analysis_prompt
from app.pipeline.context import PipelineContext, context_from_product
from app.pipeline.stages import validate_input
from app.api import routes as api_routes
from app.api import product_routes as product_api
from app.api import import_routes as import_api
from app.api import batch_workflow_routes as workflow_api
from app.api import artifact_routes as artifact_api
from app.api import single_image_routes as single_routes
from app.api import route_support
from app.worker import actors as worker_actors
from app.api.schemas import BatchRunRequest, BulkUpdateRequest, ProductPatch, SingleImageRetryRequest


FIXTURES = Path(__file__).parent / "fixtures"


class BatchFormRunTests(unittest.TestCase):
    """运行入口必须锁定最终表单，运行后保存不得改变本次生图事实。"""

    class RouteDb:
        """隔离路由状态与查询锁，不访问实际批次数据库或消息队列。"""

        def __init__(self, batch, records, imports=None):
            self.batch = batch
            self.records = records
            self.imports = imports or []
            self.statements = []
            self.committed = False
            self.failed_step = None

        def get(self, _model, identifier):
            return next((record for record in self.records if record.id == identifier), None)

        def scalar(self, statement):
            self.statements.append(statement)
            model = statement.column_descriptions[0]["entity"]
            if model is api_routes.BatchRecord:
                return self.batch
            if model is api_routes.ProductRecord:
                return self.records[0]
            return self.failed_step

        def scalars(self, statement):
            self.statements.append(statement)
            model = statement.column_descriptions[0]["entity"]
            values = self.imports if model is api_routes.ImportRecord else self.records
            return SimpleNamespace(all=lambda: values)

        def commit(self):
            self.committed = True

    def make_state(self, *, batch_status="ready", product_status="ready", version=1):
        """构造有真实草稿模型的记录，便于验证拒绝操作后字段完全不变。"""

        batch = SimpleNamespace(
            id=uuid4(), owner_id="test-user", status=batch_status,
            config_version="v1", image_text_language="en",
            product_source="amazon", template_key="amazon-us-v1",
        )
        draft = ProductDraft(batch_id=batch.id, status=product_status, version=version)
        draft.title.value = "Current Form Product"
        draft.listing.english_title.value = "Current Form Listing With Enough English Characters"
        draft.spu.value = "CURRENT-SPU"
        draft.category_id.value = "100"
        draft.brand_id.value = "10"
        draft.weight.value = 100
        draft.product_length.value = 125
        draft.product_width.value = 80
        draft.product_height.value = 40
        draft.skus[0].sku.value = "CURRENT-SKU"
        draft.skus[0].price.value = 10
        draft.skus[0].stock.value = 20
        draft.skus[0].spec_1.value = "color:Black"
        draft.assets = [InputAsset(
            role=AssetRole.MAIN, path="main.jpg", filename="main.jpg", mime_type="image/jpeg",
            width=1000, height=1000, sha256="a" * 64,
        )]
        record = SimpleNamespace(
            id=draft.id, batch_id=batch.id, version=version, status=product_status,
            draft=draft.model_dump(mode="json"), assets=[], skus=[], spu=None,
        )
        return batch, record, draft, self.RouteDb(batch, [record])

    def assert_batch_then_product_locked(self, db):
        """加锁查询顺序一致，防止保存与入队之间互相等待。"""

        queries = [
            query for query in db.statements
            if query.column_descriptions[0]["entity"] in {api_routes.BatchRecord, api_routes.ProductRecord}
        ][:2]
        self.assertEqual(
            [query.column_descriptions[0]["entity"] for query in queries],
            [api_routes.BatchRecord, api_routes.ProductRecord],
        )
        for query in queries:
            self.assertIsNotNone(query._for_update_arg)

    def test_product_dimensions_and_fixed_component_colors_are_preserved_as_one_sku(self) -> None:
        product = ProductDraft()
        product.product_length.value = 120
        product.product_width.value = 80
        product.product_height.value = 40
        product.skus[0].sku.value = "SKU-ONE"
        product.component_colors = ["A", "B", "C", "D"]
        with tempfile.TemporaryDirectory() as directory:
            context = context_from_product(product, Path(directory))
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(facts["sku_count"], 1)
            self.assertEqual(facts["component_colors"], ["A", "B", "C", "D"])
            self.assertEqual(
                facts["specification_copy"],
                "商品长度：120 mm\n商品宽度：80 mm\n商品高度：40 mm",
            )
            self.assertIn("商品采用 A、B、C、D 四种颜色组合。", facts["generation_product_copy"])
            self.assertIn("不得将组成色转换为颜色选项", facts["generation_contract"])
            self.assertNotIn("package_dimensions", facts)

    def test_patch_rejects_active_batches_and_products_without_mutating_form(self) -> None:
        """队列后与各执行阶段保存都被拒绝，不增加版本、不改变草稿。"""

        cases = [(status, "ready") for status in ("queued", "running")]
        cases += [("ready", status) for status in (
            "queued", "collecting", "ranking", "generating_copy",
            "generating_images", "uploading_assets", "exporting",
        )]
        for batch_status, product_status in cases:
            with self.subTest(batch=batch_status, product=product_status):
                batch, record, draft, db = self.make_state(
                    batch_status=batch_status, product_status=product_status,
                )
                original = json.dumps(record.draft, sort_keys=True)
                draft.title.value = "Changed After Run"
                with patch.object(product_api, "sync_product_children") as sync, patch.object(
                    api_routes.run_product, "send",
                ) as send, self.assertRaises(HTTPException) as raised:
                    api_routes.patch_product(
                        record.id, ProductPatch(version=record.version, draft=draft), db, "test-user",
                    )
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(record.version, 1)
                self.assertEqual(json.dumps(record.draft, sort_keys=True), original)
                self.assertFalse(db.committed)
                sync.assert_not_called()
                send.assert_not_called()
                if batch_status in ("queued", "running"):
                    self.assertEqual(len(db.statements), 1)
                    self.assertIsNotNone(db.statements[0]._for_update_arg)
                else:
                    self.assert_batch_then_product_locked(db)

    def test_patch_rejects_stale_versions_for_every_template_without_mutating_form(self) -> None:
        for template_key in ("amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1"):
            with self.subTest(template_key=template_key):
                batch, record, draft, db = self.make_state(version=5)
                batch.template_key = template_key
                original = json.dumps(record.draft, sort_keys=True)
                draft.title.value = "Unsaved changes on another computer"
                with patch.object(product_api, "sync_product_children") as sync, self.assertRaises(HTTPException) as raised:
                    api_routes.patch_product(
                        record.id, ProductPatch(version=4, draft=draft), db, "test-user",
                    )
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(raised.exception.detail["code"], "VERSION_CONFLICT")
                self.assertEqual(raised.exception.detail["server_version"], 5)
                self.assertEqual(raised.exception.detail["server_draft"], record.draft)
                self.assertEqual(record.version, 5)
                self.assertEqual(json.dumps(record.draft, sort_keys=True), original)
                self.assertFalse(db.committed)
                self.assert_batch_then_product_locked(db)
                sync.assert_not_called()

    def test_create_product_rejects_active_batch_before_insert(self) -> None:
        batch, _, _, db = self.make_state(batch_status="queued", product_status="queued")
        draft = ProductDraft(batch_id=batch.id)
        with self.assertRaises(HTTPException) as raised:
            api_routes.create_product(batch.id, draft, db, "test-user")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIsNotNone(db.statements[0]._for_update_arg)
        self.assertFalse(db.committed)

    def test_create_product_replay_returns_existing_record(self) -> None:
        batch, record, draft, db = self.make_state()
        response = api_routes.create_product(batch.id, draft, db, "test-user")

        self.assertEqual(response.id, record.id)
        self.assertEqual(response.version, record.version)
        self.assertIsNotNone(db.statements[0]._for_update_arg)
        self.assertFalse(db.committed)

    def test_repeated_confirm_is_idempotent_under_version_lock(self) -> None:
        _, record, _, db = self.make_state(batch_status="ready", product_status="ready")
        response = api_routes.confirm_product(record.id, db, "test-user")

        self.assertEqual(response.status, ProductStatus.READY)
        self.assertEqual(record.version, 1)
        self.assert_batch_then_product_locked(db)
        self.assertFalse(db.committed)

    def test_confirm_ignores_unrelated_draft_errors_but_keeps_batch_conflicts(self) -> None:
        """逐商品确认不等待其他草稿填完；目标商品自身的跨商品冲突仍会返回。"""

        batch, record, _, db = self.make_state(batch_status="draft", product_status="draft")
        other = ProductDraft(batch_id=batch.id)
        other_record = SimpleNamespace(
            id=other.id, batch_id=batch.id, version=1, status="draft",
            draft=other.model_dump(mode="json"), assets=[], skus=[], spu=None,
        )
        db.records.append(other_record)
        with patch.object(product_api, "refresh_batch_status"):
            response = api_routes.confirm_product(record.id, db, "test-user")
        self.assertEqual(response.status, ProductStatus.READY)

        record.status = "draft"
        confirmed = ProductDraft.model_validate(record.draft)
        confirmed.status = ProductStatus.DRAFT
        confirmed.spu.value = "DUPLICATE"
        record.draft = confirmed.model_dump(mode="json")
        other.spu.value = "DUPLICATE"
        other_record.draft = other.model_dump(mode="json")
        with self.assertRaises(HTTPException) as raised:
            api_routes.confirm_product(record.id, db, "test-user")
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("DUPLICATE_BATCH_SPU", str(raised.exception.detail))

    def test_bulk_update_rejects_all_rows_before_any_mutation(self) -> None:
        """存在一个运行商品时，批量修改不能先写入其他商品。"""

        for batch_status, product_status in (("queued", "ready"), ("running", "ready"), ("ready", "generating_images")):
            with self.subTest(batch=batch_status, product=product_status):
                batch, first, _, db = self.make_state(batch_status=batch_status)
                second_draft = ProductDraft(batch_id=batch.id, status=product_status)
                second = SimpleNamespace(
                    id=second_draft.id, batch_id=batch.id, version=1, status=product_status,
                    draft=second_draft.model_dump(mode="json"), assets=[], skus=[],
                )
                db.records.append(second)
                originals = [json.dumps(record.draft, sort_keys=True) for record in db.records]
                with self.assertRaises(HTTPException) as raised:
                    api_routes.bulk_update(batch.id, BulkUpdateRequest(
                        product_ids=[first.id, second.id], fields={"brand_id": 42},
                    ), db, "test-user")
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual([record.version for record in db.records], [1, 1])
                self.assertEqual([json.dumps(record.draft, sort_keys=True) for record in db.records], originals)
                self.assertFalse(db.committed)
                if batch_status in ("queued", "running"):
                    self.assertEqual(len(db.statements), 1)
                    self.assertIsNotNone(db.statements[0]._for_update_arg)
                else:
                    self.assert_batch_then_product_locked(db)

    def test_terminal_products_remain_editable(self) -> None:
        """执行锁仅作用于活动状态，终态仍可保存新版本。"""

        for status in ("completed", "completed_with_blockers", "failed", "cancelled"):
            with self.subTest(status=status):
                _, record, draft, db = self.make_state(batch_status=status, product_status=status)
                draft.title.value = "Saved After Completion"
                with patch.object(product_api, "sync_product_children"):
                    response = api_routes.patch_product(
                        record.id, ProductPatch(version=1, draft=draft), db, "test-user",
                    )
                self.assertEqual(response.title.value, "Saved After Completion")
                self.assertEqual(record.version, 2)
                self.assertTrue(db.committed)

    def test_run_freezes_current_version_before_commit_and_dispatch(self) -> None:
        """入队前更新旧版本输入，明确空值不从导入原文补回；同版本优化保留快照。"""

        batch, record, draft, db = self.make_state(version=2)
        draft.listing.description.value = ""
        draft.listing.raw_text = "Description: Stale Imported Description\nLength: 999 mm"
        record.draft = draft.model_dump(mode="json")
        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            output = storage_root / "batches" / str(batch.id) / "pipeline" / "products" / str(record.id)
            previous = draft.model_copy(deep=True)
            previous.version = 1
            previous.listing.english_title.value = "Stale Listing"
            previous.product_length.value = 999
            context_from_product(previous, output, image_text_language="zh-CN")
            snapshot_calls = []

            def freeze(current, path, **options):
                self.assertEqual(record.status, "ready")
                self.assertFalse(db.committed)
                snapshot_calls.append((current.model_copy(deep=True), path, options))
                return context_from_product(current, path, **options)

            def dispatch(identifier, token):
                self.assertTrue(db.committed)
                self.assertTrue((output / "inputs" / "product_facts.json").is_file())
                self.assertEqual(identifier, str(record.id))
                self.assertEqual(token, record.dispatch_token)

            with patch.object(route_support, "get_settings", return_value=SimpleNamespace(storage_root=storage_root)), patch.object(
                route_support, "context_from_product", side_effect=freeze,
            ), patch.object(api_routes.run_product, "send", side_effect=dispatch) as send:
                api_routes.run_batch(batch.id, BatchRunRequest(), db, "test-user")
            frozen = json.loads((output / "inputs" / "product_facts.json").read_text(encoding="utf-8"))
            optimized = ProductDraft.model_validate(record.draft)
            optimized.listing.english_title.value = "LLM Optimized Title"
            context_from_product(
                optimized, output, product_source="amazon",
                image_text_language="en", template_key="amazon-us-v1",
            )
            after_copy = json.loads((output / "inputs" / "product_facts.json").read_text(encoding="utf-8"))

        self.assertEqual(snapshot_calls[0][1], output)
        self.assertEqual(snapshot_calls[0][2], {
            "config_version": "v1", "product_source": "amazon",
            "image_text_language": "en", "template_key": "amazon-us-v1",
        })
        self.assertEqual(frozen["generation_input_version"], 2)
        self.assertEqual(frozen["image_text_language"], "en")
        self.assertIn("Current Form Listing", frozen["generation_product_copy"])
        self.assertNotIn("Stale", frozen["generation_product_copy"])
        self.assertEqual(frozen["specification_copy"], "商品长度：125 mm\n商品宽度：80 mm\n商品高度：40 mm")
        self.assertEqual(after_copy["generation_product_copy"], frozen["generation_product_copy"])
        self.assertEqual(record.status, "queued")
        self.assertEqual(record.version, 2)
        send.assert_called_once_with(str(record.id), record.dispatch_token)
        self.assert_batch_then_product_locked(db)

    def test_run_snapshot_failure_does_not_queue_or_dispatch(self) -> None:
        """输入固化失败时保留 ready 状态，不能先提交队列消息。"""

        batch, record, _, db = self.make_state()
        original = json.dumps(record.draft, sort_keys=True)
        with patch.object(route_support, "context_from_product", side_effect=OSError("storage unavailable")), patch.object(
            api_routes.run_product, "send",
        ) as send, self.assertRaisesRegex(OSError, "storage unavailable"):
            api_routes.run_batch(batch.id, BatchRunRequest(), db, "test-user")
        self.assertEqual(batch.status, "ready")
        self.assertEqual(record.status, "ready")
        self.assertEqual(json.dumps(record.draft, sort_keys=True), original)
        self.assertFalse(db.committed)
        send.assert_not_called()

    def test_run_rejects_pending_or_failed_imports_before_snapshot(self) -> None:
        """批次包含未收口导入时，即使已有商品 ready 也不能提前启动。"""

        for status in ("pending", "parsing", "waiting_rate_limit", "failed"):
            with self.subTest(status=status):
                batch, record, _, db = self.make_state()
                db.imports = [SimpleNamespace(id=uuid4(), status=status, created_at=datetime.now(timezone.utc))]
                with patch.object(workflow_api, "_snapshot_generation_inputs") as freeze, patch.object(
                    api_routes.run_product, "send",
                ) as send, self.assertRaises(HTTPException) as raised:
                    api_routes.run_batch(batch.id, BatchRunRequest(), db, "test-user")
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(record.status, "ready")
                freeze.assert_not_called()
                send.assert_not_called()

    def test_batch_validation_rejects_cross_product_spu_and_sku_duplicates(self) -> None:
        first = ProductDraft()
        second = ProductDraft()
        first.spu.value = "Shared-SPU"
        second.spu.value = "Shared-SPU"
        first.skus[0].sku.value = "Shared-SKU"
        second.skus[0].sku.value = "Shared-SKU"

        issues = validate_products([first, second], "amazon-us-v1")
        codes = [issue.code for issue in issues]
        self.assertEqual(codes.count("DUPLICATE_BATCH_SPU"), 2)
        self.assertEqual(codes.count("DUPLICATE_BATCH_SKU"), 2)

    def test_retry_freezes_new_saved_version_before_dispatch(self) -> None:
        """允许重试的商品只锁商品行并刷新保存的新版本，沿用批次语言。"""

        batch, record, draft, db = self.make_state(batch_status="completed_with_blockers", product_status="failed", version=3)
        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            output = storage_root / "batches" / str(batch.id) / "pipeline" / "products" / str(record.id)
            previous = draft.model_copy(deep=True)
            previous.version = 2
            previous.listing.english_title.value = "Stale Listing"
            context_from_product(previous, output)
            with patch.object(route_support, "get_settings", return_value=SimpleNamespace(storage_root=storage_root)), patch.object(
                route_support, "context_from_product", wraps=context_from_product,
            ) as freeze, patch.object(api_routes.run_product, "send") as send:
                api_routes.retry_product(record.id, db, "test-user")
            facts = json.loads((output / "inputs" / "product_facts.json").read_text(encoding="utf-8"))
        self.assertEqual(facts["generation_input_version"], 3)
        self.assertIn("Current Form Listing", facts["generation_product_copy"])
        self.assertNotIn("Stale Listing", facts["generation_product_copy"])
        self.assertEqual(freeze.call_args.kwargs["image_text_language"], "en")
        self.assertEqual(record.status, "queued")
        self.assertEqual(record.version, 3)
        self.assertTrue(db.committed)
        send.assert_called_once_with(str(record.id), record.dispatch_token)
        batch_query, product_query = db.statements[:2]
        self.assertEqual(batch_query.column_descriptions[0]["entity"], api_routes.BatchRecord)
        self.assertIsNone(batch_query._for_update_arg)
        self.assertEqual(product_query.column_descriptions[0]["entity"], api_routes.ProductRecord)
        self.assertIsNotNone(product_query._for_update_arg)

    def test_manual_retry_starts_new_round_after_image_failure(self) -> None:
        """历史自动尝试次数不能锁死用户在模型渠道恢复后的人工重试。"""

        _, record, _, db = self.make_state(batch_status="completed_with_blockers", product_status="failed")
        db.failed_step = SimpleNamespace(error_code="IMAGE_GENERATION_FAILED", attempt=1)
        with patch.object(route_support, "context_from_product") as freeze, patch.object(
            api_routes.run_product, "send",
        ) as send:
            response = api_routes.retry_product(record.id, db, "test-user")
        self.assertEqual(response.message, "商品已重新入队")
        self.assertEqual(record.status, "queued")
        self.assertEqual(record.version, 1)
        self.assertTrue(db.committed)
        freeze.assert_called_once()
        send.assert_called_once_with(str(record.id), record.dispatch_token)

    def test_repeated_product_retry_is_idempotent_while_already_queued(self) -> None:
        """首个重试响应丢失后的重放不能再次投递，也不能把状态机 ValueError 暴露为 500。"""

        _, record, _, db = self.make_state(batch_status="queued", product_status="queued")
        with patch.object(route_support, "context_from_product") as freeze, patch.object(
            api_routes.run_product, "send",
        ) as send:
            response = api_routes.retry_product(record.id, db, "test-user")

        self.assertEqual(response.message, "商品已在队列中")
        self.assertFalse(db.committed)
        freeze.assert_not_called()
        send.assert_not_called()

    def test_legacy_empty_candidate_retry_requests_worker_recollection(self) -> None:
        batch, record, _, db = self.make_state(batch_status="completed_with_blockers", product_status="failed")
        record.stage_snapshot = {}
        db.failed_step = SimpleNamespace(status="failed", error_code="IMAGE_GENERATION_REQUEST_FAILED")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "batches" / str(batch.id) / "pipeline" / "products" / str(record.id)
            output.mkdir(parents=True)
            (output / "reference_downloads.json").write_text(
                json.dumps({"failures": [{"reason": "empty_candidate_pool"}]}), encoding="utf-8",
            )
            (output / "reference_candidate_pool.json").write_text("[]", encoding="utf-8")
            with patch.object(route_support, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory))), patch.object(
                route_support, "context_from_product",
            ), patch.object(api_routes.run_product, "send") as send:
                api_routes.retry_product(record.id, db, "test-user")
            self.assertTrue((output / "reference_candidate_pool.json").exists())
        self.assertEqual(record.stage_snapshot["reference_retry_scope"], "candidates")
        self.assertEqual(record.version, 1)
        send.assert_called_once()

    def test_failed_reference_slot_retry_requeues_product_prerequisites(self) -> None:
        batch, record, _, _ = self.make_state(batch_status="completed_with_blockers", product_status="failed")
        record.stage_snapshot = {}
        step = api_routes.PipelineStepRecord(
            id=uuid4(), product_id=record.id, name="generate_images", status="failed",
            attempt=1, config_version="v1", error_code="REFERENCE_CANDIDATES_EMPTY",
        )
        task = api_routes.ImageGenerationTaskRecord(
            id=uuid4(), product_id=record.id, step_id=step.id,
            slot="03_features_function", position=4, status="failed", attempt=1,
        )

        class Db(self.RouteDb):
            def scalar(inner_self, statement):
                model = statement.column_descriptions[0]["entity"]
                if model is api_routes.PipelineStepRecord:
                    return step
                if model is api_routes.ImageGenerationTaskRecord:
                    return task
                return super().scalar(statement)

        db = Db(batch, [record])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            route_support, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory)),
        ), patch.object(route_support, "context_from_product"), patch.object(
            api_routes.run_product, "send",
        ) as product_send, patch.object(api_routes.run_image_generation_slot, "send") as image_send:
            response = api_routes.retry_generated_image(record.id, task.slot, db, "test-user")
        self.assertIn("修复候选或参考图", response.message)
        self.assertEqual(record.status, "queued")
        self.assertEqual(record.stage_snapshot["reference_retry_scope"], "candidates")
        self.assertEqual(task.status, "failed")
        product_send.assert_called_once()
        image_send.assert_not_called()

    def test_single_image_retry_queues_only_the_selected_slot(self) -> None:
        """单图重试不能改商品终态、父步骤状态或顺带恢复其他槽位。"""

        batch, record, _, _db = self.make_state(
            batch_status="completed", product_status="completed",
        )
        step = api_routes.PipelineStepRecord(
            id=uuid4(), product_id=record.id, name="generate_images",
            status="succeeded", attempt=1, config_version="v1",
        )
        task = api_routes.ImageGenerationTaskRecord(
            id=uuid4(), product_id=record.id, step_id=step.id,
            slot="03_features_function", position=4, status="succeeded", attempt=1,
        )

        class Db(self.RouteDb):
            def scalar(inner_self, statement):
                inner_self.statements.append(statement)
                model = statement.column_descriptions[0]["entity"]
                if model is api_routes.BatchRecord:
                    return batch
                if model is api_routes.ProductRecord:
                    return record
                if model is api_routes.PipelineStepRecord:
                    return step
                if model is api_routes.ImageGenerationTaskRecord:
                    return task
                return None

        db = Db(batch, [record])
        with patch.object(api_routes.run_image_generation_slot, "send") as send:
            response = api_routes.retry_generated_image(
                record.id, "03_features_function", db, "test-user",
            )

        self.assertIn("不会自动重建 XLSX", response.message)
        self.assertEqual(record.status, "completed")
        self.assertEqual(step.status, "succeeded")
        self.assertEqual(task.status, "queued")
        self.assertTrue(task.manual_retry)
        self.assertEqual(task.progress["state"], "queued")
        self.assertTrue(task.dispatch_token)
        send.assert_called_once_with(str(task.id), task.dispatch_token)

        with patch.object(api_routes.run_image_generation_slot, "send") as send, self.assertRaises(HTTPException) as raised:
            api_routes.retry_generated_image(record.id, task.slot, db, "test-user")
        self.assertEqual(raised.exception.status_code, 409)
        send.assert_not_called()

        second_task = api_routes.ImageGenerationTaskRecord(
            id=uuid4(), product_id=record.id, step_id=step.id,
            slot="02_detail_closeup", position=3, status="succeeded", attempt=1,
        )
        with patch.object(api_routes.run_image_generation_slot, "send") as send:
            task = second_task
            api_routes.retry_generated_image(record.id, second_task.slot, db, "test-user")
        self.assertEqual(second_task.status, "queued")
        send.assert_called_once_with(str(second_task.id), second_task.dispatch_token)

    def test_refresh_export_rejects_active_image_slot(self) -> None:
        batch, record, _, _db = self.make_state(
            batch_status="completed", product_status="completed",
        )
        task = api_routes.ImageGenerationTaskRecord(
            id=uuid4(), product_id=record.id, step_id=uuid4(),
            slot="03_features_function", position=4, status="running", attempt=2,
        )

        class Db(self.RouteDb):
            def scalars(inner_self, statement):
                inner_self.statements.append(statement)
                model = statement.column_descriptions[0]["entity"]
                values = [task] if model is api_routes.ImageGenerationTaskRecord else [record]
                return SimpleNamespace(all=lambda: values)

        db = Db(batch, [record])
        with patch.object(api_routes, "finalize_batch_if_terminal") as finalize, self.assertRaises(HTTPException) as raised:
            api_routes.refresh_batch_export(batch.id, db, "test-user")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertFalse(db.committed)
        finalize.assert_not_called()

    def test_cancel_batch_locks_batch_then_products_and_preserves_terminal_rows(self) -> None:
        """取消与 worker 回写使用相同锁顺序，且不改写已经结束的商品。"""

        batch, active, _, db = self.make_state(batch_status="running", product_status="generating_images")
        completed_draft = ProductDraft(batch_id=batch.id, status="completed")
        completed = SimpleNamespace(
            id=completed_draft.id, batch_id=batch.id, version=1, status="completed",
            draft=completed_draft.model_dump(mode="json"), assets=[], skus=[],
        )
        db.records.append(completed)

        api_routes.cancel_batch(batch.id, db, "test-user")

        self.assert_batch_then_product_locked(db)
        self.assertEqual(active.status, "cancelled")
        self.assertEqual(ProductDraft.model_validate(active.draft).status, ProductStatus.CANCELLED)
        self.assertEqual(completed.status, "completed")
        self.assertEqual(batch.status, "cancelled")
        self.assertIsNotNone(batch.cancel_requested_at)
        self.assertTrue(db.committed)

    def test_cancel_batch_rejects_finished_batch_without_active_image_retry(self) -> None:
        batch, record, _, db = self.make_state(batch_status="completed", product_status="completed")

        with self.assertRaises(HTTPException) as raised:
            api_routes.cancel_batch(batch.id, db, "test-user")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(batch.status, "completed")
        self.assertFalse(db.committed)


class ContractTests(unittest.TestCase):
    def test_terminal_finalizer_exports_after_last_failure_or_cancellation(self) -> None:
        """任意最后终态都触发一次幂等批次导出，而不是只依赖成功路径。"""

        for last_status, expected_batch_status in (
            (ProductStatus.FAILED, "completed_with_blockers"),
            (ProductStatus.CANCELLED, "cancelled"),
        ):
            with self.subTest(last_status=last_status):
                batch = SimpleNamespace(id=uuid4(), status="running")
                statuses = (
                    [ProductStatus.COMPLETED, last_status]
                    if last_status == ProductStatus.FAILED else [last_status, last_status]
                )
                products = []
                for status in statuses:
                    draft = ProductDraft(batch_id=batch.id, status=status)
                    products.append(SimpleNamespace(
                        id=draft.id, batch_id=batch.id, status=status.value,
                        draft=draft.model_dump(mode="json"), created_at=datetime.now(timezone.utc),
                    ))

                class Db:
                    def scalar(self, _statement):
                        return batch

                    def scalars(self, _statement):
                        return SimpleNamespace(all=lambda: products)

                with patch.object(worker_actors, "_export_finished_batch", return_value=set()) as export:
                    self.assertTrue(worker_actors.finalize_batch_if_terminal(Db(), batch.id))
                export.assert_called_once()
                self.assertEqual(batch.status, expected_batch_status)

    def test_vision_prompt_preserves_source_language_for_template_adapter(self) -> None:
        prompt = _analysis_prompt(["product.jpg"], "五点描述：保温防漏", [])
        self.assertIn("中文保持中文、英文保持英文", prompt)
        self.assertIn("禁止翻译、润色、扩写", prompt)
        self.assertIn("发布模板会在后续独立转换", prompt)

    def test_vision_form_data_fills_empty_listing_and_first_sku(self) -> None:
        """视觉表单只填空字段，保留现有 TXT/人工值并支持模板 SKU 数值列。"""
        product = ProductDraft()
        product.title.value = "已有标题"
        apply_vision_form_data(product, {
            "product_name": "模型标题",
            "description": "商品描述",
            "selling_points": ["卖点一"],
            "sku": "VISION-1",
            "price": "9.9",
            "inventory": "12",
            "category": "不应写入类目 ID",
        }, source_file="商品.txt")
        self.assertEqual(product.title.value, "已有标题")
        self.assertEqual(product.listing.description.value, "商品描述")
        self.assertEqual(product.listing.bullet_points[0].value, "卖点一")
        self.assertEqual(product.skus[0].sku.value, "VISION-1")
        self.assertEqual(product.skus[0].price.value, 9.9)
        self.assertEqual(product.skus[0].stock.value, 12)
        self.assertEqual(product.category_id.value, None)

    def test_unknown_status_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ProductDraft(status="unknown")

    def test_empty_sku_input_creates_one_empty_row(self) -> None:
        product = ProductDraft(skus=[])
        self.assertEqual(len(product.skus), 1)
        self.assertIsNone(product.skus[0].sku.value)

    def test_variant_image_slots_are_unique_only_after_sku_linking(self) -> None:
        sku_id = uuid4()
        linked_assets = [
            InputAsset(
                role=AssetRole.SPEC_2_IMAGE, path=f"dimension-{index}.jpg", filename=f"dimension-{index}.jpg",
                mime_type="image/jpeg", width=100, height=100, sha256=str(index) * 64, sku_id=sku_id,
            )
            for index in (1, 2)
        ]
        with self.assertRaisesRegex(ValidationError, "每个 SKU 的 spec_2_image 槽位只能选择一张图片"):
            ProductDraft(skus=[SkuDraft(id=sku_id)], assets=linked_assets)

        pending_assets = [asset.model_copy(update={"sku_id": None}) for asset in linked_assets]
        product = ProductDraft(assets=pending_assets)
        self.assertEqual(len(product.assets), 2)

    def test_sku_image_upload_is_disabled_by_default(self) -> None:
        sku = SkuDraft()
        asset = InputAsset(
            role=AssetRole.SKU, path="sku.jpg", filename="sku.jpg", mime_type="image/jpeg",
            width=100, height=100, sha256="a" * 64, sku_labels=["Black", "Large"],
        )
        self.assertFalse(sku.upload_sku_image)
        self.assertEqual(asset.sku_labels, ["Black", "Large"])

    def test_legacy_asset_roles_are_normalized(self) -> None:
        base = {
            "path": "legacy.jpg", "filename": "legacy.jpg", "mime_type": "image/jpeg",
            "width": 100, "height": 100, "sha256": "a" * 64,
        }
        self.assertEqual(InputAsset(role="feature", **base).role, AssetRole.DETAIL)
        self.assertEqual(InputAsset(role="front", **base).role, AssetRole.OTHER)

    def test_confirm_validation_enforces_web_field_rules(self) -> None:
        product = ProductDraft()
        product.title.value = "中文短标题"
        product.spu.value = "SPU-1"
        product.category_id.value = "100000"
        product.brand_id.value = "brand"
        product.weight.value = 1
        product.product_length.value = 10
        product.product_width.value = 20
        product.product_height.value = 30
        product.assets = [InputAsset(
            role="main", path="main.jpg", filename="main.jpg", mime_type="image/jpeg",
            width=100, height=100, sha256="b" * 64,
        )]
        product.skus[0].sku.value = "S" * 151
        product.skus[0].price.value = 1
        product.skus[0].stock.value = 100000
        product.skus[0].spec_1.value = "color：Black"
        product.skus[0].spec_2.value = "size:"
        codes = {issue.code for issue in validate_product(product)}
        self.assertTrue({"TITLE_FORMAT", "ID_FORMAT", "SKU_TOO_LONG", "STOCK_FORMAT", "SPEC_FORMAT"} <= codes)

    def test_amazon_validation_rejects_unconverted_chinese_listing_fields(self) -> None:
        product = ProductDraft()
        product.listing.bullet_points[0].value = "中文五点不能直接发布"
        issues = validate_product(product, "amazon-us-v1")
        self.assertTrue(any(
            issue.code == "LISTING_LANGUAGE" and issue.field == "listing.bullet_points.0"
            for issue in issues
        ))

    def test_openapi_contains_single_image_and_result_routes(self) -> None:
        paths = app.openapi()["paths"]
        self.assertIn("/api/v1/single-image-jobs", paths)
        self.assertIn("/api/v1/single-image-jobs/{job_id}/retry", paths)
        self.assertIn("/api/v1/batches/{batch_id}/validated-result.xlsx", paths)
        self.assertIn("/api/v1/files/{file_id}", paths)

    def test_single_image_response_keeps_language_specific_description_fields(self) -> None:
        """中文单图任务响应不得把图生文结果错误筛成英文键。"""

        job = SimpleNamespace(
            id=uuid4(), owner_id="test-user", status="completed",
            created_at=datetime(2026, 9, 29, tzinfo=timezone.utc), updated_at=None,
            image_text_language="zh-CN", upload_to_oss=False,
            stage_snapshot={"description": {
                "product_title_zh": "保温水壶",
                "search_keyword_zh": "保温水壶",
                "product_description_zh": "带盖保温水壶",
                "exact_search_queries_zh": ["保温水壶"],
                "reference_search_queries_zh": ["便携水壶"],
                "must_have_terms_zh": ["水壶"],
                "hard_exclusions_zh": ["奶瓶"],
            }}, result={}, retry_count=0, next_retry_at=None,
            error_code=None, error_message=None,
        )

        class EmptyDb:
            def scalars(self, _query):
                return _Values([])

        class _Values:
            def __init__(self, values):
                self.values = values

            def all(self):
                return self.values

        response = single_routes._single_job_response(EmptyDb(), job)
        self.assertEqual(response.stage_snapshot["description"]["product_title_zh"], "保温水壶")
        self.assertNotIn("product_title_en", response.stage_snapshot["description"])

    def test_single_image_response_filters_managed_files_by_owner(self) -> None:
        """历史接口不能因异常归属记录泄露其他用户的文件元数据。"""

        job = SimpleNamespace(
            id=uuid4(), owner_id="test-user", status="completed",
            created_at=None, updated_at=None, product_source="amazon",
            image_text_language="zh-CN", upload_to_oss=False,
            stage_snapshot={}, result={}, retry_count=0, next_retry_at=None,
            error_code=None, error_message=None,
        )

        class RecordingDb:
            statement = None

            def scalars(self, statement):
                self.statement = statement
                return SimpleNamespace(all=lambda: [])

        db = RecordingDb()
        single_routes._single_job_response(db, job)
        self.assertIn("managed_files.owner_id", str(db.statement))

    def test_single_image_response_redacts_nested_storage_paths(self) -> None:
        job = SimpleNamespace(
            id=uuid4(), owner_id="test-user", status="completed",
            created_at=None, updated_at=None, product_source="amazon",
            image_text_language="zh-CN", upload_to_oss=False,
            stage_snapshot={
                "selection": {
                    "selected_files": [r"D:\storage\reference.jpg"],
                    "selected_sources": [{
                        "file": r"D:\storage\reference.jpg",
                        "url": "https://example.test/reference.jpg",
                    }],
                },
            },
            result={
                "top1": {
                    "reference_selected_images": [{
                        "file": r"D:\storage\reference.jpg",
                        "url": "https://example.test/reference.jpg",
                    }],
                },
            },
            retry_count=0, next_retry_at=None, error_code=None, error_message=None,
        )

        db = SimpleNamespace(scalars=lambda _statement: SimpleNamespace(all=lambda: []))
        response = single_routes._single_job_response(db, job)
        serialized = response.model_dump(mode="json")
        self.assertNotIn(r"D:\storage", json.dumps(serialized))
        self.assertEqual(
            response.result["top1"]["reference_selected_images"][0]["url"],
            "https://example.test/reference.jpg",
        )

    def test_delete_single_image_job_only_removes_expected_job_directory(self) -> None:
        """删除路径由 storage root 和 job UUID 构造，不能由文件记录扩大范围。"""

        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            job_id = uuid4()
            task_dir = storage_root / "single-image" / str(job_id)
            input_path = task_dir / "input" / "source.jpg"
            input_path.parent.mkdir(parents=True)
            input_path.write_bytes(b"input")
            sibling = storage_root / "single-image" / "keep" / "artifact.jpg"
            sibling.parent.mkdir(parents=True)
            sibling.write_bytes(b"keep")
            job = SimpleNamespace(id=job_id, status="completed", input_path=str(input_path))

            class DeleteDb:
                deleted = None
                committed = False

                def get_bind(self):
                    return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

                def execute(self, _statement):
                    return None

                def delete(self, value):
                    self.deleted = value

                def commit(self):
                    self.committed = True

            db = DeleteDb()
            with patch.object(single_routes, "_owned_single_job", return_value=job), patch.object(
                single_routes, "get_settings", return_value=SimpleNamespace(storage_root=storage_root),
            ):
                response = single_routes.delete_single_image_job(job_id, db, "test-user")

            self.assertEqual(response.message, "任务已删除")
            self.assertTrue(db.committed)
            self.assertIs(db.deleted, job)
            self.assertFalse(task_dir.exists())
            self.assertTrue(sibling.exists())

    def test_delete_single_image_job_waits_for_active_worker_lock(self) -> None:
        """取消状态不代表 worker 已停止；持锁时删除必须返回冲突。"""

        job_id = uuid4()
        job = SimpleNamespace(id=job_id, status="cancelled", input_path="unused")

        class LockedDb:
            def get_bind(self):
                return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

            def scalar(self, _statement, _params):
                return False

        with patch.object(single_routes, "_owned_single_job", return_value=job):
            with self.assertRaises(HTTPException) as raised:
                single_routes.delete_single_image_job(job_id, LockedDb(), "test-user")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("停止中", raised.exception.detail)

    def test_delete_single_image_job_restores_files_when_database_commit_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            job_id = uuid4()
            task_dir = storage_root / "single-image" / str(job_id)
            input_path = task_dir / "input" / "source.jpg"
            input_path.parent.mkdir(parents=True)
            input_path.write_bytes(b"input")
            job = SimpleNamespace(id=job_id, status="completed", input_path=str(input_path))

            class FailingDb:
                rolled_back = False

                def get_bind(self):
                    return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

                def execute(self, _statement):
                    return None

                def delete(self, _value):
                    return None

                def commit(self):
                    raise RuntimeError("database unavailable")

                def rollback(self):
                    self.rolled_back = True

            db = FailingDb()
            with patch.object(single_routes, "_owned_single_job", return_value=job), patch.object(
                single_routes, "get_settings", return_value=SimpleNamespace(storage_root=storage_root),
            ):
                with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                    single_routes.delete_single_image_job(job_id, db, "test-user")

            self.assertTrue(db.rolled_back)
            self.assertTrue(input_path.exists())
            self.assertFalse((storage_root / "single-image" / ".deleted" / str(job_id)).exists())

    def test_manual_image_retry_is_not_blocked_by_previous_attempt_count(self) -> None:
        """人工点击重试应重新入队，不把历史自动重试次数当作永久上限。"""

        job = SimpleNamespace(
            id=uuid4(), status="failed", retry_slot=None, next_retry_at=None,
            error_code="IMAGE_RETRY_EXHAUSTED", error_message="failed",
            stage_snapshot={"image_attempt_counts": {"00_product_main_plain": 2}},
        )
        db = SimpleNamespace(commit=lambda: None)
        with patch.object(single_routes, "_owned_single_job", return_value=job) as owned_job, patch.object(
            single_routes.run_single_image_job, "send",
        ) as send:
            response = single_routes.retry_single_image_job(
                job.id,
                SingleImageRetryRequest(slot="00_product_main_plain"),
                db,
                "test-user",
            )

        self.assertEqual(response.message, "任务已重新入队")
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.retry_slot, "00_product_main_plain")
        owned_job.assert_called_once_with(db, job.id, "test-user", for_update=True)
        send.assert_called_once_with(str(job.id))

    def test_single_image_job_lookup_can_lock_row_for_retry(self) -> None:
        """重试状态检查必须请求数据库行锁，阻止并发重复入队。"""

        job_id = uuid4()
        job = SimpleNamespace(id=job_id, owner_id="test-user")

        class LockCheckingDb:
            statement = None

            def scalar(self, statement):
                self.statement = statement
                return job

        db = LockCheckingDb()
        self.assertIs(
            single_routes._owned_single_job(db, job_id, "test-user", for_update=True),
            job,
        )
        self.assertIsNotNone(db.statement._for_update_arg)

    def test_fixture_counts_distinguish_products_and_skus(self) -> None:
        expected = [(1, 1), (1, 2), (3, 4)]
        for fixture, counts in zip(sorted(FIXTURES.glob("*.json")), expected):
            batch = Batch.model_validate_json(fixture.read_text(encoding="utf-8"))
            self.assertEqual((batch.product_count, batch.sku_count), counts)

    def test_issue_locates_product_sku_and_field(self) -> None:
        product = ProductDraft(skus=[SkuDraft()])
        issue = ValidationIssue(
            level="error", code="SKU_REQUIRED", message="SKU不能为空",
            product_id=product.id, sku="", field="skus.0.sku",
        )
        self.assertEqual(issue.product_id, product.id)
        self.assertEqual(issue.field, "skus.0.sku")

    def test_state_machine_rejects_skipped_stage(self) -> None:
        ensure_product_transition(ProductStatus.DRAFT, ProductStatus.READY)
        with self.assertRaises(ValueError):
            ensure_product_transition(ProductStatus.DRAFT, ProductStatus.GENERATING_COPY)


class ImporterTests(unittest.TestCase):
    def test_amazon_template_translates_chinese_vision_sources_before_form_fill(self) -> None:
        """视觉保留中文原文，Amazon 模板适配器再翻译并写入受限英文栏位。"""

        product = ProductDraft(form_data={
            "vision_source_title": "便携保温杯",
            "vision_source_bullets": ["长效保温", "防漏杯盖"],
            "vision_source_description": "适合通勤使用。",
            "vision_source_search_terms": "保温杯 通勤水杯",
        })
        response = {
            "id": "vision-publication-adapter",
            "choices": [{"message": {"content": json.dumps({
                "title": "Portable Insulated Travel Tumbler",
                "bullet_points": ["Long-lasting insulation", "Leak-resistant lid", "", "", ""],
                "description": "Designed for everyday commuting.",
                "search_terms": "insulated travel tumbler commuter cup",
            })}}],
        }
        with patch("app.importers.translation.http_json", return_value=response) as request:
            product, audit = adapt_listing_for_template(product, "amazon-us-v1", {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "text-model",
            }, source_file="vision_api")

        self.assertEqual(product.form_data["vision_source_title"], "便携保温杯")
        self.assertEqual(product.listing.english_title.value, "Portable Insulated Travel Tumbler")
        self.assertEqual(product.listing.bullet_points[0].value, "Long-lasting insulation")
        self.assertEqual(product.listing.bullet_points[1].value, "Leak-resistant lid")
        self.assertEqual(product.listing.description.value, "Designed for everyday commuting.")
        self.assertEqual(product.listing.search_terms.value, "insulated travel tumbler commuter cup")
        self.assertEqual(audit["adapter"], "amazon-us")
        self.assertEqual(audit["target_language"], "en-US")
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["remaining_fields"], [])
        request.assert_called_once()

    def test_import_hash_ignores_loose_file_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            (first / "source-001.txt").write_text("same text", encoding="utf-8")
            (first / "source-002.json").write_text('{"spu":"A"}', encoding="utf-8")
            (second / "source-001.json").write_text('{"spu":"A"}', encoding="utf-8")
            (second / "source-002.txt").write_text("same text", encoding="utf-8")
            self.assertEqual(import_content_sha256(first), import_content_sha256(second))

    def test_loose_images_and_txt_form_one_product(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = root / "listing.txt"
            text.write_text("标题：Travel Bottle", encoding="utf-8")
            first = root / "front.png"
            second = root / "side.png"
            Image.new("RGB", (24, 24), "red").save(first)
            Image.new("RGB", (24, 24), "blue").save(second)
            product = import_loose_files([first, text, second])
            self.assertEqual(product.title.value, "Travel Bottle")
            self.assertEqual(len(product.assets), 2)
            self.assertEqual([asset.position for asset in product.assets], [0, 1])

    def test_utf8_and_gbk_txt(self) -> None:
        for encoding in ("utf-8-sig", "gbk"):
            with self.subTest(encoding=encoding), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "listing.txt"
                path.write_bytes("标题：Travel Bottle\n1. Keeps drinks cold\n2. Leak resistant".encode(encoding))
                product = import_txt(path)
                self.assertEqual(product.listing.english_title.value, "Travel Bottle")
                self.assertEqual(product.listing.bullet_points[1].value, "Leak resistant")

    def test_bilingual_listing_uses_english_sections_and_expands_skus(self) -> None:
        """英文 Listing 严格取英文区块，并按 TXT 中的 SKU 块生成多个变体。"""
        content = """【建议标题｜中文】
中文标题不应写入英文栏位

【Suggested Title | English】
English Wand Title

【五点描述｜中文】
1. 中文卖点

【Bullet Points | English】
1. English bullet one
2. English bullet two

【产品描述｜中文】
中文描述不应写入英文产品描述

【Product Description | English】
English product description

【搜索词建议｜中文】
中文搜索词

【Search Terms | English】
english search terms

【属性建议】

商品SKU编号：SKU-001-S
规格1："size:small"
商品SKU-001-S价格：20(RMB)
商品SKU-001-S库存：100(个）

商品SKU编号：SKU-001-M
规格1："size:medium"
商品SKU-001-M价格：20(RMB)
商品SKU-001-M库存：100(个）
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)

        self.assertEqual(product.title.value, "English Wand Title")
        self.assertEqual(product.listing.english_title.value, "English Wand Title")
        self.assertEqual(product.listing.description.value, "English product description")
        self.assertEqual(product.listing.search_terms.value, "english search terms")
        self.assertEqual([item.sku.value for item in product.skus], ["SKU-001-S", "SKU-001-M"])
        self.assertEqual([item.spec_1.value for item in product.skus], ["size:small", "size:medium"])
        self.assertEqual([item.price.value for item in product.skus], [20, 20])
        self.assertEqual([item.stock.value for item in product.skus], [100, 100])

    def test_loose_bilingual_listing_keeps_chinese_sources_for_translation(self) -> None:
        """兼容自然语言标题；缺少英文时保留中文 Listing 源字段供翻译。"""
        content = """中文标题（建议）：
兔耳桌面收纳盒

English title (suggested):
Cute Bunny-Ear Desktop Organizer Box

五点描述 / Key bullets:
1. 兔耳可拆结构，便于装配。
2. 抽屉式收纳，取用直观。

详情描述 / Product description:
把桌面上的小物件收进一个有表情的小盒子。

搜索词建议 / Search terms:
bunny ear organizer, cute desk storage
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)

        self.assertEqual(product.listing.english_title.value, "Cute Bunny-Ear Desktop Organizer Box")
        self.assertEqual([item.value for item in product.listing.bullet_points], [None] * 5)
        self.assertEqual(product.form_data["title_zh"], "兔耳桌面收纳盒")
        self.assertEqual(len(product.form_data["bullets_zh"]), 2)
        self.assertEqual(product.form_data["description_zh"], "把桌面上的小物件收进一个有表情的小盒子。")
        self.assertEqual(product.listing.search_terms.value, "bunny ear organizer, cute desk storage")

    def test_asset_guide_numbered_lines_never_become_listing_bullets(self) -> None:
        """资产指南的图片顺序编号不能被旧兼容解析器写入五点字段。"""
        guide = """Amazon listing asset guide

Image order suggestion:
1. amazon_01_main_white.png - Amazon main image: pure white background, no text.
2. amazon_06_features.png - feature overview.
3. amazon_05_three_view_dimensions.png - approximate dimensions.
4. amazon_07_ear_assembly.png - assembly explanation.
5. amazon_02_front_view.png - clean front view.
"""
        listing = """中文标题（建议）：
兔耳桌面收纳盒

English title (suggested):
Cute Bunny-Ear Desktop Organizer Box

五点描述 / Key bullets:
1. 兔耳可拆结构，便于装配。
2. 抽屉式收纳，取用直观。
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide_path = root / "amazon_asset_guide.txt"
            listing_path = root / "amazon_listing_copy_zh_en.txt"
            guide_path.write_text(guide, encoding="utf-8")
            listing_path.write_text(listing, encoding="utf-8")
            product = import_loose_files([guide_path, listing_path])

        self.assertEqual([item.value for item in product.listing.bullet_points], [None] * 5)
        self.assertEqual(len(product.form_data["bullets_zh"]), 2)
        self.assertNotIn("amazon_01_main_white.png", str(product.form_data["bullets_zh"]))

    def test_chinese_listing_fields_are_translated_into_english_columns(self) -> None:
        """上传解析只保留中文源字段，翻译服务成功后才写入英文 Listing。"""
        content = """中文标题（建议）：
兔耳桌面收纳盒

五点描述 / Key bullets:
1. 兔耳可拆结构。
2. 抽屉式收纳。

详情描述 / Product description:
适合整理桌面小物。

搜索词建议 / Search terms:
桌面收纳盒，兔耳盒
"""
        response = {
            "id": "translation-1",
            "choices": [{"message": {"content": json.dumps({
                "title": "Bunny Ear Desktop Organizer",
                "bullet_points": ["Removable ears", "Drawer storage", "", "", ""],
                "description": "A compact desktop organizer for small items.",
                "search_terms": "bunny ear organizer, desk storage box",
            })}}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)
        self.assertIsNone(product.listing.english_title.value)
        with patch("app.importers.translation.http_json", return_value=response) as request:
            product, audit = translate_missing_listing_fields(product, {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "text-model",
            })
        self.assertEqual(product.title.value, "Bunny Ear Desktop Organizer")
        self.assertEqual(product.listing.english_title.value, "Bunny Ear Desktop Organizer")
        self.assertEqual(product.listing.bullet_points[0].value, "Removable ears")
        self.assertEqual(product.listing.description.value, "A compact desktop organizer for small items.")
        self.assertEqual(product.listing.search_terms.value, "bunny ear organizer, desk storage box")
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["remaining_fields"], [])
        self.assertEqual(request.call_args.args[0], "https://text.example/v1/chat/completions")

    def test_exact_chinese_bullet_section_reaches_translation_and_form_snapshot(self) -> None:
        """精确中文五点区块必须进入翻译，并在序列化后的表单草稿中保留结果。"""

        content = """【建议标题｜中文】
便携收纳盒
【五点描述｜中文】
1. 可拆结构
2. 抽屉收纳
3. 圆角外观
4. 模块化打印
5. 打印提示
【产品描述｜中文】
适合桌面整理。
【搜索词建议｜中文】
桌面收纳盒
"""
        response = {
            "id": "translation-exact-chinese",
            "choices": [{"message": {"content": json.dumps({
                "title": "Portable Desktop Organizer",
                "bullet_points": [
                    "Removable structure", "Drawer storage", "Rounded design",
                    "Modular printing", "Printing guidance",
                ],
                "description": "Designed for desktop organization.",
                "search_terms": "desktop organizer box",
            })}}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)

        self.assertEqual(product.form_data["bullets_zh"], [
            "可拆结构", "抽屉收纳", "圆角外观", "模块化打印", "打印提示",
        ])
        with patch("app.importers.translation.http_json", return_value=response) as request:
            product, audit = translate_missing_listing_fields(product, {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "text-model",
            })

        snapshot = ProductDraft.model_validate(product.model_dump(mode="json"))
        self.assertEqual(
            [item.value for item in snapshot.listing.bullet_points],
            ["Removable structure", "Drawer storage", "Rounded design", "Modular printing", "Printing guidance"],
        )
        self.assertEqual(audit["translated_fields"], ["title", "bullet_points", "description", "search_terms"])
        self.assertEqual(audit["remaining_fields"], [])
        request.assert_called_once()

    def test_exact_english_bullet_sections_drop_display_numbers(self) -> None:
        """旧方括号格式的 1-5 序号只用于展示，不应写入五点正文。"""
        content = """【Suggested Title | English】
Travel Organizer
【五点描述｜中文】
【Bullet Points | English】
1. Leak resistant
2. Easy to carry
【产品描述｜中文】
【Product Description | English】
Compact description
【搜索词建议｜中文】
【Search Terms | English】
travel organizer
【属性建议】
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)
        self.assertEqual(product.listing.bullet_points[0].value, "Leak resistant")
        self.assertEqual(product.listing.bullet_points[1].value, "Easy to carry")

    def test_english_listing_values_take_priority_over_chinese_sources(self) -> None:
        """同一 TXT 同时提供中英文时，英文值直接进入表单且不触发翻译。"""
        content = """中文标题（建议）：
中文标题不应覆盖英文

English title (suggested):
English Organizer Title

五点描述 / Key bullets:
1. 中文卖点
2. 第二个中文卖点

English key bullets:
1. English bullet one
2. English bullet two

详情描述 / Product description:
中文详情

English description:
English product description

搜索词建议 / Search terms:
中文搜索词

English search terms:
english organizer search
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)

        # 自然语言标签的 English key bullets/description/search terms 也应被识别。
        self.assertEqual(product.listing.english_title.value, "English Organizer Title")
        self.assertEqual(product.listing.bullet_points[0].value, "English bullet one")
        self.assertEqual(product.listing.bullet_points[1].value, "English bullet two")
        self.assertEqual(product.listing.description.value, "English product description")
        self.assertEqual(product.listing.search_terms.value, "english organizer search")
        self.assertEqual(product.form_data["title_zh"], "中文标题不应覆盖英文")
        self.assertEqual(product.form_data["bullets_zh"], ["中文卖点", "第二个中文卖点"])

        with patch("app.importers.translation.http_json") as request:
            product, audit = translate_missing_listing_fields(product, {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "text-model",
            })
        request.assert_not_called()
        self.assertFalse(audit["called"])
        self.assertEqual(product.listing.description.value, "English product description")

    def test_translated_listing_survives_form_snapshot_round_trip(self) -> None:
        """翻译结果序列化后仍是前端 ProductDraft 表单使用的英文值。"""
        content = """中文标题（建议）：
便携收纳盒
五点描述 / Key bullets:
1. 可拆结构
2. 抽屉收纳
3. 圆角外观
4. 模块化打印
5. 打印提示
详情描述 / Product description:
适合桌面整理。
搜索词建议 / Search terms:
桌面收纳盒
"""
        response = {
            "id": "translation-round-trip",
            "choices": [{"message": {"content": json.dumps({
                "title": "Portable Desktop Organizer",
                "bullet_points": [
                    "Removable structure", "Drawer storage", "Rounded design",
                    "Modular printing", "Printing guidance",
                ],
                "description": "Designed for desktop organization.",
                "search_terms": "desktop organizer box",
            })}}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)
        with patch("app.importers.translation.http_json", return_value=response):
            product, audit = translate_missing_listing_fields(product, {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "text-model",
            })
        self.assertTrue(audit["ok"])
        snapshot = ProductDraft.model_validate(product.model_dump(mode="json"))
        self.assertEqual(snapshot.title.value, "Portable Desktop Organizer")
        self.assertEqual(snapshot.listing.english_title.value, "Portable Desktop Organizer")
        self.assertEqual(
            [item.value for item in snapshot.listing.bullet_points],
            ["Removable structure", "Drawer storage", "Rounded design", "Modular printing", "Printing guidance"],
        )
        self.assertEqual(snapshot.listing.description.value, "Designed for desktop organization.")
        self.assertEqual(snapshot.listing.search_terms.value, "desktop organizer box")

    def test_json_dimensions_require_unit_and_normalize_to_mm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "facts.json"
            path.write_text('{"product_length":12.5,"product_width":2,"product_height":3}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DIMENSION_UNIT_REQUIRED"):
                from app.importers import import_json
                import_json(path)
            path.write_text('{"dimension_unit":"cm","product_length":12.5,"product_width":2,"product_height":3}', encoding="utf-8")
            from app.importers import import_json
            product = import_json(path)
            self.assertEqual(product.product_length.value, 125)
            self.assertEqual(product.product_width.value, 20)

    def test_json_colors_are_component_colors_without_expanding_skus(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "facts.json"
            path.write_text(
                '{"colors":["A","B","C","D"],"skus":[{"sku":"SKU-ONE"}]}',
                encoding="utf-8",
            )
            from app.importers import import_json
            product = import_json(path)
            self.assertEqual(product.component_colors, ["A", "B", "C", "D"])
            self.assertEqual(len(product.skus), 1)
            self.assertEqual(product.skus[0].sku.value, "SKU-ONE")
            self.assertIsNone(product.skus[0].spec_1.value)

    def test_manual_value_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text("标题：Imported Title", encoding="utf-8")
            product = ProductDraft()
            product.listing.english_title.value = "Manual Title"
            product.listing.english_title.source = "manual"
            result = import_txt(path, product)
            self.assertEqual(result.listing.english_title.value, "Manual Title")
            self.assertIn("listing.english_title", result.conflicts)

    def test_chinese_generic_title_does_not_fill_english_listing_field(self) -> None:
        """缺少 English 区块时，中文通用标题不能伪装成英文标题。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text("标题：中文商品标题", encoding="utf-8")
            product = import_txt(path)
        self.assertIsNone(product.title.value)
        self.assertIsNone(product.listing.english_title.value)

    def test_zip_path_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "bad.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("../escape.txt", "bad")
            with self.assertRaisesRegex(ValueError, "ZIP_PATH_TRAVERSAL"):
                import_zip(archive, root / "product")

    def test_multi_zip_products_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archives: list[Path] = []
            for index, color in enumerate(("red", "blue"), 1):
                image = root / f"image-{index}.png"
                Image.new("RGB", (24, 24), color).save(image)
                archive = root / f"product-{index}.zip"
                with zipfile.ZipFile(archive, "w") as output:
                    output.writestr("listing.txt", f"标题：Product {index}")
                    output.write(image, "main.png")
                archives.append(archive)
            products = import_zips(archives, root / "imports")
            self.assertEqual([item.title.value for item in products], ["Product 1", "Product 2"])
            self.assertNotEqual(products[0].assets[0].sha256, products[1].assets[0].sha256)
            self.assertNotEqual(Path(products[0].assets[0].path).parent, Path(products[1].assets[0].path).parent)


class PipelineIsolationTests(unittest.TestCase):
    def test_product_context_filters_optional_variant_images(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for index in range(7):
                path = root / f"asset-{index}.png"
                Image.new("RGB", (16, 16), "white").save(path)
                paths.append(path)

            sku = SkuDraft()
            sku.spec_1.value = "color:Black"
            sku.spec_3.value = "style:Classic"
            product = ProductDraft(skus=[sku], assets=[
                InputAsset(role=AssetRole.MAIN, path=str(paths[0]), filename=paths[0].name,
                           mime_type="image/png", width=16, height=16, sha256="0" * 64),
                InputAsset(role=AssetRole.SKU, sku_id=sku.id, sku_labels=["Black"],
                           path=str(paths[1]), filename=paths[1].name, mime_type="image/png",
                           width=16, height=16, sha256="1" * 64),
                InputAsset(role=AssetRole.SPEC_1_IMAGE, sku_id=sku.id,
                           path=str(paths[2]), filename=paths[2].name, mime_type="image/png",
                           width=16, height=16, sha256="2" * 64),
                InputAsset(role=AssetRole.SPEC_2_IMAGE, sku_id=sku.id,
                           path=str(paths[3]), filename=paths[3].name, mime_type="image/png",
                           width=16, height=16, sha256="3" * 64),
                InputAsset(role=AssetRole.SPEC_3_IMAGE, sku_id=sku.id,
                           path=str(paths[4]), filename=paths[4].name, mime_type="image/png",
                           width=16, height=16, sha256="4" * 64),
                InputAsset(role=AssetRole.SKU,
                           path=str(paths[5]), filename=paths[5].name, mime_type="image/png",
                           width=16, height=16, sha256="5" * 64),
                InputAsset(role=AssetRole.SPEC_1_IMAGE,
                           path=str(paths[6]), filename=paths[6].name, mime_type="image/png",
                           width=16, height=16, sha256="6" * 64),
            ])

            context = context_from_product(product, root / "default")
            self.assertEqual(
                [asset.role for asset in context.input_assets],
                ["main", "spec_1_image", "spec_3_image"],
            )
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(facts["skus"][0]["id"], str(sku.id))
            self.assertFalse(facts["skus"][0]["upload_sku_image"])

            sku.upload_sku_image = True
            enabled = context_from_product(product, root / "enabled")
            self.assertEqual(
                [asset.role for asset in enabled.input_assets],
                ["main", "sku", "spec_1_image", "spec_3_image"],
            )
            self.assertEqual(enabled.input_assets[1].sku_labels, ["Black"])

    def test_product_context_uses_registered_template(self) -> None:
        template = get_platform_template("amazon-us-v1")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "main.png"
            Image.new("RGB", (16, 16), "white").save(image)
            product = ProductDraft()
            product.listing.english_title.value = "Travel Bottle"
            from app.importers.service import _asset

            product.assets = [_asset(image, "main")]
            context = context_from_product(product, root / "output")
            self.assertEqual(context.import_template_path, template.template_path)
            self.assertIn("Travel Bottle", context.seed_listing_path.read_text(encoding="utf-8"))
            product.listing.english_title.value = "Optimized Title"
            context_from_product(product, root / "output")
            self.assertNotIn("Optimized Title", context.seed_listing_path.read_text(encoding="utf-8"))

    def test_stage_manifest_is_reused_for_same_product_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listing = root / "listing.txt"
            guide = root / "guide.txt"
            facts = root / "facts.json"
            template = root / "template.xlsx"
            mapping = root / "mapping.json"
            prompt = root / "prompt.txt"
            modules = root / "modules.json"
            for path in (listing, guide, facts, template, mapping, prompt, modules):
                path.write_text("{}", encoding="utf-8")
            image = root / "main.png"
            Image.new("RGB", (16, 16), "white").save(image)
            context = PipelineContext(
                seed_listing_path=listing, asset_guide_path=guide, seed_images=[image],
                product_facts_path=facts, import_template_path=template, import_mapping_path=mapping,
                image_prompt_path=prompt, image_modules_path=modules, output_dir=root / "output",
            )
            first = validate_input(context)
            second = validate_input(context)
            self.assertFalse(first.reused)
            self.assertTrue(second.reused)


if __name__ == "__main__":
    unittest.main()
