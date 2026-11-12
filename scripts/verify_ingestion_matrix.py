"""Bounded, opt-in acceptance against the two sources of a local Docker batch.

Uses real FastAPI upload/save handlers and the real import actor synchronously.
No queue is submitted. The durable ledger is reserved BEFORE each upload/API call.
Run inside the app container; never prints credentials or image response bodies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import http_client
from app.api import batch_routes, import_routes, product_routes
from app.api.validation import validate_product
from app.db.models import BatchRecord, ImportRecord, ProductRecord
from app.db.session import SessionLocal
from app.domain.contracts import ProductDraft
from app.export.templates import TEMPLATES
from app.io_utils import save_json
from app.settings import get_settings
from app.worker.actors import parse_import

TEMPLATE_KEYS = ("amazon-us-v1", "miaoshou-crossborder-v1", "douyin-miaoshou-v1")
CJK = re.compile(r"[\u3400-\u9fff]")


def load_ledger(root: Path) -> dict:
    path = root / "ledger.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
        "version": 1, "max_trials_per_entry_template": 2,
        "max_product_calls_per_trial": 2, "max_image_calls_per_trial": 2, "trials": [],
    }


def persist_trial(root: Path, trial: dict, *, reserve: bool = False) -> None:
    import fcntl

    identity = tuple(trial[k] for k in ("entry", "template", "source"))
    with (root / "ledger.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ledger = load_ledger(root)
        existing = next((t for t in ledger["trials"]
                         if tuple(t[k] for k in ("entry", "template", "source")) == identity), None)
        if reserve:
            group = [t for t in ledger["trials"] if t["entry"] == trial["entry"] and t["template"] == trial["template"]]
            if existing or len(group) >= 2:
                raise RuntimeError("Trial budget exhausted; no API call made")
            trial["attempt"] = len(group) + 1
        if existing is None:
            ledger["trials"].append(trial)
        else:
            existing.clear()
            existing.update(trial)
        save_json(root / "ledger.json", ledger)


def source_inventory(batch_id: UUID) -> tuple[BatchRecord, dict[str, Path]]:
    with SessionLocal() as db:
        batch = db.get(BatchRecord, batch_id)
        if batch is None:
            raise ValueError("Source batch does not exist")
        records = db.scalars(select(ImportRecord).where(ImportRecord.batch_id == batch_id)).all()
        archives = [r for r in records if Path(r.storage_path).suffix.lower() == ".zip"]
        images = [r for r in records if r.kind == "product_processing"]
        if len(archives) != 1 or len(images) != 1:
            raise ValueError("Expected exactly one archive and one product-processing source")
        image_files = [p for p in Path(images[0].storage_path).iterdir()
                       if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}]
        archive_images = [p for p in (Path(archives[0].storage_path).parent / "extracted").rglob("*")
                          if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}]
        if len(image_files) != 1 or len(archive_images) != 1:
            raise ValueError("Expected one original image per source")
        return batch, {"archive": Path(archives[0].storage_path),
                       "archive_image": archive_images[0], "image": image_files[0]}


def audit_draft(draft: ProductDraft, template: str) -> dict:
    english = template != "douyin-miaoshou-v1"
    fields = {
        "title": draft.title.value, "main_image_title": draft.main_image_title.value,
        "main_image_subtitle": draft.main_image_subtitle.value,
        **{f"component_color_{i}": v for i, v in enumerate(draft.component_colors)},
    }
    if template == "amazon-us-v1":
        fields.update({"listing.title": draft.listing.english_title.value,
                       "listing.description": draft.listing.description.value,
                       "listing.search_terms": draft.listing.search_terms.value,
                       **{f"listing.bullet_{i}": v.value for i, v in enumerate(draft.listing.bullet_points)}})
    else:
        fields.update({"attributes": draft.form_data.get("attributes"),
                       "dimension_details": draft.form_data.get("dimension_details")})
    for i, sku in enumerate(draft.skus):
        fields.update({f"sku_{i}.{name}": getattr(sku, name).value
                       for name in ("sku_spec_name", "spec_1", "spec_2", "spec_3")})
    language_errors = {k: v for k, v in fields.items() if v and english and CJK.search(str(v))}
    if not english:
        for key in ("title", "main_image_title", "main_image_subtitle"):
            if fields[key] and not CJK.search(str(fields[key])):
                language_errors[key] = fields[key]
    preparation = draft.form_data.get("_preparation") or {}
    retrieval_errors = {}
    for language, values in preparation.get("retrieval", {}).items():
        for key, value in values.items():
            texts = value if isinstance(value, list) else [value]
            for text in texts:
                if not text:
                    continue
                if (language == "en" and CJK.search(str(text))) or (language == "zh-CN" and not CJK.search(str(text))):
                    retrieval_errors[f"{language}.{key}"] = value
    issues = [v.model_dump(mode="json") for v in validate_product(draft, template)]
    missing = [i for i in issues if i["code"] == "REQUIRED_FIELD"]
    errors = [i for i in issues if i["level"] == "error" and i["code"] != "REQUIRED_FIELD"]
    primary = True
    if len(draft.skus) == 1 and draft.component_colors:
        spec = str(draft.skus[0].spec_1.value or "").split(":", 1)[-1].strip()
        primary = spec.casefold() == draft.component_colors[0].casefold()
    return {"fields": fields, "language_errors": language_errors, "retrieval_language_errors": retrieval_errors,
            "preparation_errors": preparation.get("errors", {}), "validation_errors": errors,
            "missing_required": missing, "primary_color_correct": primary,
            "dimensions_mm": [getattr(draft, k).value for k in ("product_length", "product_width", "product_height")],
            "weight_kg": draft.weight.value,
            "skus": [{k: getattr(sku, k).value for k in ("sku", "price", "stock")} for sku in draft.skus],
            "passed": not (language_errors or retrieval_errors or preparation.get("errors") or errors or not primary)}


def audit_sources(root: Path) -> None:
    """Compare fields with the two source files, without any external request."""
    from PIL import Image

    with patch("app.http_client._request_json", side_effect=RuntimeError("AUDIT_NO_NETWORK")), SessionLocal() as db:
        for trial in load_ledger(root)["trials"]:
            results = []
            for product in db.scalars(select(ProductRecord).where(ProductRecord.batch_id == UUID(trial["batch_id"]))).all():
                draft = ProductDraft.model_validate(product.draft)
                audit = audit_draft(draft, trial["template"])
                errors = []
                if not draft.title.value or not draft.spu.value or len(draft.skus) != 1 or not draft.skus[0].sku.value:
                    errors.append("Missing publication title/ID or incorrect SKU count")
                mains = [asset for asset in draft.assets if asset.role.value == "main"]
                if len(mains) != 1:
                    errors.append("Expected one usable native main-image asset")
                else:
                    try:
                        with Image.open(mains[0].path) as image:
                            image.verify()
                    except (OSError, ValueError):
                        errors.append("Main-image asset is missing or invalid")
                if trial["source"] == "image":
                    if audit["dimensions_mm"] != [76, 66, 72]:
                        errors.append("Beaver dimensions must be 76 x 66 x 72 mm")
                    expected = "焦糖棕" if trial["template"] == "douyin-miaoshou-v1" else "caramel brown"
                    if not draft.component_colors or draft.component_colors[0].casefold() != expected:
                        errors.append("Beaver first printed palette entry must be Caramel Brown")
                    if len(draft.component_colors) != 4:
                        errors.append("Beaver must retain all four component colors")
                elif trial["entry"] == "imports":
                    if audit["dimensions_mm"] != [100, 100, 150]:
                        errors.append("Rocket document dimensions must convert to 100 x 100 x 150 mm")
                    sku = draft.skus[0]
                    if (draft.spu.value, sku.sku.value, sku.price.value, sku.stock.value) != (
                        "SPU-239878", "SKU-239878", 12.8, 100,
                    ):
                        errors.append("Source SPU/SKU/price/stock were altered")
                    expected = "紫色" if trial["template"] == "douyin-miaoshou-v1" else "purple"
                    if str(sku.spec_1.value or "").split(":", 1)[-1].casefold() != expected:
                        errors.append("Rocket document color specification must remain Purple")
                elif any(value is not None for value in audit["dimensions_mm"]):
                    errors.append("Rocket image has no printed measurements; must not invent dimensions")
                audit["source_expectation_errors"] = errors
                audit["passed"] = audit["passed"] and not errors
                audit["weight_source"] = draft.weight.source.value
                results.append({"id": str(product.id), **audit})
            trial["products"] = results
            trial["passed"] = (trial.get("import_status") == "completed" and len(results) == 1
                               and all(r["passed"] for r in results) and trial.get("save_api_calls") == 0)
            persist_trial(root, trial)
            folder = root / f"{trial['template']}-{trial['entry']}-{trial['source']}"
            save_json(folder / "result.json", trial)
            print(json.dumps({"source_audit": [trial["entry"], trial["template"], trial["source"]],
                              "passed": trial["passed"], "errors": [r["source_expectation_errors"] for r in results]},
                             ensure_ascii=False))


def execute_trial(root: Path, source_batch: BatchRecord, sources: dict[str, Path],
                  entry: str, template: str, source_name: str) -> dict:
    ledger = load_ledger(root)
    group = [t for t in ledger["trials"] if t["entry"] == entry and t["template"] == template]
    if len(group) >= 2 or any(t["source"] == source_name for t in group):
        raise RuntimeError("Trial budget exhausted or source already tested; no API call made")
    trial = {"entry": entry, "template": template, "source": source_name,
             "attempt": len(group) + 1, "state": "reserved", "api_calls": []}
    persist_trial(root, trial, reserve=True)
    trial_dir = root / f"{template}-{entry}-{source_name}"
    trial_dir.mkdir(parents=True, exist_ok=False)
    raw_request = http_client._request_json
    saving = False

    def guarded(request, **kwargs):
        if saving:
            raise RuntimeError("ACCEPTANCE_SAVE_CALLED_MODEL: request blocked")
        model = kwargs.get("model", "")
        kind = "image" if "image" in model.lower() else "product"
        used = sum(c["kind"] == kind for c in trial["api_calls"])
        if kwargs.get("attempt", 1) > 1 or used >= 2:
            raise RuntimeError(f"ACCEPTANCE_API_BUDGET: blocked {kind} retry")
        call = {"kind": kind, "model": model, "state": "reserved",
                "request_bytes": len(request.data or b"")}
        trial["api_calls"].append(call)
        persist_trial(root, trial)
        started = time.monotonic()
        try:
            response = raw_request(request, **kwargs)
            call["state"] = "succeeded"
            if kind == "product":
                save_json(trial_dir / f"response-{len(trial['api_calls'])}.json", response)
            return response
        except BaseException as error:
            call.update(state="failed", error_type=type(error).__name__)
            raise
        finally:
            call["seconds"] = round(time.monotonic() - started, 3)
            persist_trial(root, trial)

    app = FastAPI()
    for router in (batch_routes.router, import_routes.router, product_routes.router):
        app.include_router(router)
    client = TestClient(app)
    headers = {"X-User-Id": source_batch.owner_id}
    language = TEMPLATES[template].copy_language.value
    filename = sources["archive"] if source_name == "archive" and entry == "imports" else (
        sources["archive_image"] if source_name == "archive" else sources["image"])
    trial["source_sha256"] = hashlib.sha256(filename.read_bytes()).hexdigest()
    started = time.monotonic()
    settings = get_settings()
    try:
        with ExitStack() as stack:
            stack.enter_context(patch("app.http_client._request_json", side_effect=guarded))
            stack.enter_context(patch.object(parse_import, "send"))
            stack.enter_context(patch.object(settings, "max_rate_limit_retries", 1))
            created = client.post("/api/v1/batches", headers=headers, json={
                "name": f"验收-{template}-{entry}-{source_name}-1111",
                "template_key": template, "image_text_language": language,
            })
            created.raise_for_status()
            trial["batch_id"] = created.json()["id"]
            persist_trial(root, trial)
            with filename.open("rb") as stream:
                upload = client.post(f"/api/v1/batches/{trial['batch_id']}/{entry}",
                    headers=headers, files=[("files", (filename.name, stream, "application/octet-stream"))],
                    data={"mode": "single_product"} if entry == "product-processing" else {"kind": "auto"})
            trial["upload_http"] = upload.status_code
            upload.raise_for_status()
            ids = upload.json()["import_ids"]
            if len(ids) != 1:
                raise RuntimeError("Expected exactly one import per trial")
            trial["import_id"] = ids[0]
            trial["state"] = "running"
            persist_trial(root, trial)
            print(json.dumps({"started": {k: trial[k] for k in ("entry", "template", "source", "attempt", "import_id")}}), flush=True)
            parse_import.fn(ids[0])
            with SessionLocal() as db:
                record = db.get(ImportRecord, UUID(ids[0]))
                trial.update(import_status=record.status, error_code=record.error_code,
                             error_message=record.error_message, timings=(record.summary or {}).get("timings"))
                products = db.scalars(select(ProductRecord).where(ProductRecord.batch_id == UUID(trial["batch_id"]))).all()
                trial["products"] = []
                for product in products:
                    draft = ProductDraft.model_validate(product.draft)
                    save_json(trial_dir / "draft.json", draft.model_dump(mode="json"))
                    audit = audit_draft(draft, template)
                    trial["products"].append({"id": str(product.id), **audit})
                    before = len(trial["api_calls"])
                    # A category-only save must be quick and must not invoke a model.
                    draft.category_id.value = "1"
                    save_started = time.monotonic()
                    saving = True
                    saved = client.patch(f"/api/v1/products/{product.id}", headers=headers, json={
                        "version": product.version, "draft": draft.model_dump(mode="json")})
                    saving = False
                    trial["save_seconds"] = round(time.monotonic() - save_started, 3)
                    trial["save_http"] = saved.status_code
                    trial["save_api_calls"] = len(trial["api_calls"]) - before
                    saved.raise_for_status()
            trial["passed"] = (record.status == "completed" and len(products) == 1
                               and all(p["passed"] for p in trial["products"]) and trial.get("save_api_calls") == 0)
            trial["state"] = "completed"
    except BaseException as error:
        trial.update(state="failed", passed=False, exception_type=type(error).__name__,
                     exception=str(error)[:500])
    finally:
        trial["seconds"] = round(time.monotonic() - started, 3)
        persist_trial(root, trial)
        save_json(trial_dir / "result.json", trial)
    print(json.dumps({"finished": {k: trial.get(k) for k in (
        "entry", "template", "source", "attempt", "state", "import_status", "passed", "seconds",
        "api_calls", "save_seconds", "save_api_calls", "exception",
    )}, "audits": [{k: p[k] for k in (
        "language_errors", "retrieval_language_errors", "preparation_errors", "validation_errors",
        "primary_color_correct", "dimensions_mm",
    )} for p in trial.get("products", [])]}, ensure_ascii=False), flush=True)
    return trial


def replay_saved(root: Path) -> None:
    """Apply improved local validation to saved real responses without a new request."""
    from app.api.service import sync_product_children
    from app.generation.text import _response_text, extract_json_object
    from app.product_preparation import apply_prepared_content, bind_preparation

    for trial in load_ledger(root)["trials"]:
        if trial.get("passed"):
            continue
        trial_dir = root / f"{trial['template']}-{trial['entry']}-{trial['source']}"
        responses = sorted(trial_dir.glob("response-*.json"))
        if not responses:
            continue
        if trial.get("import_status") in {"failed", "cancelled"}:
            cached_responses = [json.loads(path.read_text(encoding="utf-8")) for path in responses]
            with SessionLocal() as db:
                record = db.get(ImportRecord, UUID(trial["import_id"]))
                batch = db.get(BatchRecord, record.batch_id)
                if batch.cancel_requested_at is not None:
                    raise RuntimeError("Offline replay must not resume a manually cancelled batch")
                if record.status == "cancelled" and record.error_message != "商品处理已取消，结果不会回填":
                    raise RuntimeError("Offline replay refuses an unrecognized cancellation")
                record.status = "pending"
                record.next_retry_at = None
                record.error_code = record.error_message = None
                db.commit()
            def cached_only(request, **kwargs):
                if "image" in kwargs.get("model", "").lower() or not cached_responses:
                    raise RuntimeError("OFFLINE_REPLAY_NO_NETWORK")
                return cached_responses.pop(0)
            with patch("app.http_client._request_json", side_effect=cached_only), patch.object(parse_import, "send"):
                parse_import.fn(trial["import_id"])
            with SessionLocal() as db:
                record = db.get(ImportRecord, UUID(trial["import_id"]))
                trial["offline_replay"] = {"api_calls": 0, "original_import_status": trial["import_status"]}
                trial["import_status"] = record.status
                trial["error_code"], trial["error_message"] = record.error_code, record.error_message
                trial["products"] = [{"id": str(p.id), **audit_draft(ProductDraft.model_validate(p.draft), trial["template"])}
                                     for p in db.scalars(select(ProductRecord).where(ProductRecord.batch_id == UUID(trial["batch_id"]))).all()]
                owner = db.get(BatchRecord, UUID(trial["batch_id"])).owner_id
                app = FastAPI()
                app.include_router(product_routes.router)
                with patch("app.http_client._request_json", side_effect=RuntimeError("OFFLINE_REPLAY_NO_NETWORK")):
                    for item in trial["products"]:
                        product = db.get(ProductRecord, UUID(item["id"]))
                        draft = ProductDraft.model_validate(product.draft)
                        draft.category_id.value = "1"
                        started = time.monotonic()
                        saved = TestClient(app).patch(f"/api/v1/products/{product.id}", headers={"X-User-Id": owner},
                            json={"version": product.version, "draft": draft.model_dump(mode="json")})
                        trial["save_seconds"] = round(time.monotonic() - started, 3)
                        trial["save_http"], trial["save_api_calls"] = saved.status_code, 0
                        saved.raise_for_status()
            trial["passed"] = record.status == "completed" and bool(trial["products"]) and all(p["passed"] for p in trial["products"])
            trial["state"] = "completed" if record.status == "completed" else "failed"
            persist_trial(root, trial)
            save_json(trial_dir / "result.json", trial)
            print(json.dumps({"cached_import_replay": trial["source"], "passed": trial["passed"],
                              "errors": [p["preparation_errors"] for p in trial["products"]]}, ensure_ascii=False))
            if trial["passed"] or trial["import_status"] != "completed":
                continue
        raw = extract_json_object(_response_text(json.loads(responses[-1].read_text(encoding="utf-8"))))
        preparation = raw.get("preparation")
        if not isinstance(preparation, dict):
            continue
        original = trial["products"]
        results = []
        with patch("app.http_client._request_json", side_effect=RuntimeError("OFFLINE_REPLAY_NO_NETWORK")), SessionLocal() as db:
            record = db.get(ImportRecord, UUID(trial["import_id"]))
            for item in original:
                product = db.get(ProductRecord, UUID(item["id"]))
                draft = ProductDraft.model_validate(product.draft)
                if trial["entry"] == "imports" and not any(a.role.value == "main" for a in draft.assets):
                    from app.config import load_dotenv
                    from app.importers import import_loose_files
                    from app.product_preparation import prepare_import_product
                    source = Path(record.storage_path)
                    files = sorted(p for p in source.iterdir() if p.is_file())
                    fresh, _, _ = prepare_import_product(import_loose_files(files), "", load_dotenv(ROOT / ".env"),
                        template_key=trial["template"], destination=source / "prepared")
                    fresh.id, fresh.batch_id = draft.id, draft.batch_id
                    fresh.category_id = draft.category_id
                    draft = fresh
                sources = draft.form_data.get("_preparation", {}).get("source_details")
                apply_prepared_content(draft, preparation, trial["template"], source_details=sources)
                bind_preparation(draft)
                draft.version = product.version + 1
                product.version = draft.version
                product.draft = draft.model_dump(mode="json")
                sync_product_children(db, product, draft)
                results.append({"id": str(product.id), **audit_draft(draft, trial["template"])})
                save_json(trial_dir / "replayed-draft.json", draft.model_dump(mode="json"))
                record.summary = {**(record.summary or {}), "publication_copy_adapter": draft.form_data["_publication_copy_audit"]}
            db.commit()
        trial.setdefault("offline_replay", {"api_calls": 0, "original_passed": trial["passed"]})
        trial.setdefault("original_products", original)
        trial["products"] = results
        trial["passed"] = bool(results) and all(r["passed"] for r in results) and trial.get("save_api_calls") == 0
        persist_trial(root, trial)
        save_json(trial_dir / "result.json", trial)
        print(json.dumps({"offline_replay": trial["entry"], "template": trial["template"],
                          "source": trial["source"], "passed": trial["passed"],
                          "errors": [r["preparation_errors"] for r in results]}, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-batch", required=True, type=UUID)
    parser.add_argument("--report-dir", required=True, type=Path)
    parser.add_argument("--entry", choices=("imports", "product-processing"))
    parser.add_argument("--template", choices=TEMPLATE_KEYS)
    parser.add_argument("--source", choices=("archive", "image"))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--replay-saved", action="store_true")
    parser.add_argument("--seed-main-cache", action="store_true")
    parser.add_argument("--audit-sources", action="store_true")
    args = parser.parse_args()
    source_batch, sources = source_inventory(args.source_batch)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    if args.audit_sources:
        audit_sources(args.report_dir)
        return
    if args.seed_main_cache:
        from app.config import load_dotenv
        from app.product_processing import ProductExtraction, shared_main_cache, cache_product_main
        config = load_dotenv(ROOT / ".env")
        for trial in load_ledger(args.report_dir)["trials"]:
            if not trial.get("passed") or trial["entry"] != "product-processing":
                continue
            with SessionLocal() as db:
                folder = Path(db.get(ImportRecord, UUID(trial["import_id"])).storage_path)
            prepared = folder / "prepared"
            facts = ProductExtraction.model_validate(json.loads((prepared / "extraction.json").read_text())["facts"])
            paths = sorted(p for p in folder.iterdir() if p.is_file())
            cache_product_main(shared_main_cache(prepared, paths, facts, config), prepared / "white-main.jpg")
        print("Seeded successful original main-image outputs; API calls=0")
        return
    if args.replay_saved:
        replay_saved(args.report_dir)
        return
    if not args.execute:
        print(json.dumps({"source_batch": str(source_batch.id), "sources": {k: str(v) for k, v in sources.items()},
                          "ledger": load_ledger(args.report_dir)}, ensure_ascii=False))
        return
    if not all((args.entry, args.template, args.source)):
        parser.error("Execution requires one explicit entry/template/source")
    execute_trial(args.report_dir, source_batch, sources, args.entry, args.template, args.source)


if __name__ == "__main__":
    main()
