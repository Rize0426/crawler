"""Compatibility facade for API helpers and handlers.

Route registration and implementations live in their business-domain modules.
"""

from fastapi import APIRouter

from app.api.route_support import *
from app.api.route_support import (
    _ACTIVE_PRODUCT_STATUSES,
    _managed_storage_target,
    _move_to_tombstone,
    _owned_batch,
    _reference_retry_scope,
    _remove_storage_path,
    _require_editable_products,
    _snapshot_generation_inputs,
    _try_lock_import_worker,
    _try_lock_product_workers,
    _utc_now,
)
from app.api.product_routes import (
    _editable_product,
    confirm_product,
    create_product,
    delete_product_asset,
    get_product,
    patch_product,
    upload_product_assets,
)
from app.api.import_routes import (
    _enqueue_uploads,
    _import_payload,
    _template_import_summary,
    cancel_product_processing,
    delete_import,
    get_import,
    list_imports,
    retry_product_processing,
    upload_import,
    upload_product_processing,
)
from app.api.batch_workflow_routes import (
    batch_events,
    bulk_update,
    cancel_batch,
    delete_batch,
    get_batch,
    recover_jobs,
    retry_product,
    run_batch,
    validate_batch,
)
from app.api.artifact_routes import (
    _artifact_matches_template,
    _batch_artifact_response,
    approve_generated_subject_review,
    download_artifact,
    download_batch_result,
    download_optimized_copy,
    download_validated_batch_result,
    list_artifacts,
    list_batch_blockers,
    list_generated_images,
    preview_artifact,
    preview_asset,
    refresh_batch_export,
    retry_generated_image,
)
from app.api.single_image_routes import (
    _owned_single_job,
    _redact_job_storage_paths,
    _single_job_response,
    cancel_single_image_job,
    create_single_image_job,
    delete_single_image_job,
    get_managed_file,
    get_single_image_job,
    list_single_image_jobs,
    retry_single_image_job,
    run_single_image_job,
    single_image_events,
)
from app.api.artifact_routes import router as artifact_router
from app.api.batch_list_routes import router as batch_list_router
from app.api.batch_routes import router as batch_router
from app.api.batch_workflow_routes import router as batch_workflow_router
from app.api.import_routes import router as import_router
from app.api.product_routes import router as product_router
from app.api.single_image_routes import router as single_image_router

router = APIRouter()
for domain_router in (
    batch_router,
    batch_list_router,
    product_router,
    import_router,
    batch_workflow_router,
    artifact_router,
    single_image_router,
):
    router.include_router(domain_router)
