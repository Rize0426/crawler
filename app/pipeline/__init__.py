"""流水线层：编排商品级阶段，禁止直接读取全局商品输入。"""

from app.pipeline.context import PipelineContext, ServiceOptions, context_from_product, default_context

__all__ = ["PipelineContext", "ServiceOptions", "context_from_product", "default_context"]
