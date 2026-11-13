"""商品与批次状态机。

商品状态只能按流水线顺序推进；失败和取消可从任一执行态进入。批次状态始终由
商品状态聚合，业务接口不得直接把批次改成完成。
"""

from app.domain.contracts import BatchStatus, ProductStatus


_FLOW = [
    ProductStatus.DRAFT,
    ProductStatus.READY,
    ProductStatus.QUEUED,
    ProductStatus.COLLECTING,
    ProductStatus.RANKING,
    ProductStatus.GENERATING_COPY,
    ProductStatus.GENERATING_IMAGES,
    ProductStatus.UPLOADING_ASSETS,
    ProductStatus.EXPORTING,
    ProductStatus.COMPLETED,
]

ALLOWED_PRODUCT_TRANSITIONS: dict[ProductStatus, set[ProductStatus]] = {
    current: {next_status, ProductStatus.FAILED, ProductStatus.CANCELLED}
    for current, next_status in zip(_FLOW, _FLOW[1:])
}
ALLOWED_PRODUCT_TRANSITIONS[ProductStatus.EXPORTING].add(ProductStatus.COMPLETED_WITH_BLOCKERS)
ALLOWED_PRODUCT_TRANSITIONS[ProductStatus.FAILED] = {ProductStatus.READY, ProductStatus.QUEUED, ProductStatus.CANCELLED}
ALLOWED_PRODUCT_TRANSITIONS[ProductStatus.COMPLETED_WITH_BLOCKERS] = {ProductStatus.READY, ProductStatus.QUEUED}
ALLOWED_PRODUCT_TRANSITIONS[ProductStatus.COMPLETED] = set()
ALLOWED_PRODUCT_TRANSITIONS[ProductStatus.CANCELLED] = set()


def ensure_product_transition(current: ProductStatus, target: ProductStatus) -> None:
    """拒绝非法跳转，错误信息可直接映射为 API 409。"""

    if target not in ALLOWED_PRODUCT_TRANSITIONS[current]:
        raise ValueError(f"非法商品状态迁移: {current.value} -> {target.value}")


def aggregate_batch_status(statuses: list[ProductStatus]) -> BatchStatus:
    """根据商品状态计算批次状态，不接受人工完成标记。"""

    if not statuses:
        return BatchStatus.DRAFT
    if all(status == ProductStatus.CANCELLED for status in statuses):
        return BatchStatus.CANCELLED
    terminal = {ProductStatus.COMPLETED, ProductStatus.COMPLETED_WITH_BLOCKERS, ProductStatus.FAILED, ProductStatus.CANCELLED}
    if all(status in terminal for status in statuses):
        if all(status == ProductStatus.COMPLETED for status in statuses):
            return BatchStatus.COMPLETED
        return BatchStatus.COMPLETED_WITH_BLOCKERS
    if any(status in {ProductStatus.COLLECTING, ProductStatus.RANKING, ProductStatus.GENERATING_COPY,
                      ProductStatus.GENERATING_IMAGES, ProductStatus.UPLOADING_ASSETS, ProductStatus.EXPORTING}
           for status in statuses):
        return BatchStatus.RUNNING
    if any(status == ProductStatus.QUEUED for status in statuses):
        return BatchStatus.QUEUED
    if all(status == ProductStatus.READY for status in statuses):
        return BatchStatus.READY
    return BatchStatus.DRAFT
