"""视觉服务的错误契约。"""

from __future__ import annotations


class VisionRateLimited(RuntimeError):
    """所有可用视觉通道均限流，任务应延迟后恢复。"""

    code = "VISION_RATE_LIMITED"

    def __init__(self, message: str, *, retry_after: float = 30.0) -> None:
        super().__init__(message)
        self.retry_after = max(1.0, min(float(retry_after), 3600.0))


class VisionTransientFailure(RuntimeError):
    """视觉服务发生瞬时传输故障，槽位任务应有限延迟恢复。"""

    code = "VISION_TRANSIENT_FAILURE"

    def __init__(self, message: str, *, retry_after: float = 20.0) -> None:
        super().__init__(message)
        self.retry_after = max(1.0, min(float(retry_after), 3600.0))


class ExternalReferenceUnavailable(RuntimeError):
    """候选池耗尽仍无可用外部商品图，允许任务层延迟重试一次。"""

    code = "EXTERNAL_REFERENCE_UNAVAILABLE"

    def __init__(self, message: str, *, code: str = "EXTERNAL_REFERENCE_UNAVAILABLE") -> None:
        super().__init__(message)
        self.code = code
