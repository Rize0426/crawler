"""Shared advisory-lock identities for API, workers and recovery scans."""

import hashlib
from uuid import UUID


def import_lock_key(batch_id: UUID, kind: str, content_sha256: str) -> int:
    scope = f"{batch_id}:{'processing' if kind == 'product_processing' else 'import'}:{content_sha256}"
    return int.from_bytes(hashlib.sha256(scope.encode()).digest()[:8], byteorder="big", signed=True)
