"""RAR 上传路由与安全解包的聚焦回归测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import rarfile
from starlette.datastructures import UploadFile

from app.api import import_routes as routes
from app.importers.service import import_archive


class _FakeScalars:
    def all(self) -> list[object]:
        return []


class _FakeDb:
    """只实现上传路由本测试会调用的最小数据库接口。"""

    def __init__(self) -> None:
        self.records: list[object] = []
        self.committed = False

    def scalars(self, _statement: object) -> _FakeScalars:
        return _FakeScalars()

    def scalar(self, _statement: object) -> int:
        return 0

    def add(self, record: object) -> None:
        self.records.append(record)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.records.clear()


class _FakeRarInfo:
    def __init__(self, filename: str, payload: bytes) -> None:
        self.filename = filename
        self.file_size = len(payload)
        self.compress_size = max(1, len(payload))
        self.payload = payload

    def is_dir(self) -> bool:
        return False

    def is_symlink(self) -> bool:
        return False


class _FakeRarFile:
    members: list[_FakeRarInfo] = []

    def __init__(self, _path: Path) -> None:
        pass

    def __enter__(self) -> _FakeRarFile:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def infolist(self) -> list[_FakeRarInfo]:
        return self.members

    def open(self, member: _FakeRarInfo) -> BytesIO:
        return BytesIO(member.payload)


class RarImportTests(unittest.TestCase):
    def test_upload_route_accepts_rar_as_an_independent_product(self) -> None:
        with TemporaryDirectory() as directory:
            database = _FakeDb()
            upload = UploadFile(filename="product.RAR", file=BytesIO(b"rar payload"))
            settings = SimpleNamespace(
                storage_root=Path(directory), max_batch_products=20, max_upload_bytes=1024,
            )
            batch = SimpleNamespace(products=[], status="draft")
            with (
                patch.object(routes, "_owned_batch", return_value=batch),
                patch.object(routes, "get_settings", return_value=settings),
                patch.object(routes.parse_import, "send") as enqueue,
            ):
                result = routes.upload_import(uuid4(), database, "user", [upload], "auto")

        self.assertEqual(result["status"], "pending")
        self.assertTrue(database.committed)
        self.assertEqual(len(database.records), 1)
        self.assertEqual(database.records[0].kind, "rar")
        self.assertTrue(database.records[0].storage_path.lower().endswith(".rar"))
        enqueue.assert_called_once_with(result["import_ids"][0])

    def test_rar_uses_shared_parser_after_safe_extraction(self) -> None:
        content = "【Suggested Title | English】\nRAR Product\n".encode()
        _FakeRarFile.members = [_FakeRarInfo("listing.txt", content)]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "product.rar"
            archive.write_bytes(b"placeholder")
            with patch("app.importers.service.rarfile.RarFile", _FakeRarFile):
                product = import_archive(archive, root / "extracted")

        self.assertEqual(product.listing.english_title.value, "RAR Product")

    def test_rar_path_traversal_is_rejected_before_extraction(self) -> None:
        _FakeRarFile.members = [_FakeRarInfo("../escape.txt", b"bad")]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "bad.rar"
            archive.write_bytes(b"placeholder")
            with (
                patch("app.importers.service.rarfile.RarFile", _FakeRarFile),
                self.assertRaisesRegex(ValueError, "RAR_PATH_TRAVERSAL"),
            ):
                import_archive(archive, root / "extracted")

    def test_missing_rar_backend_has_actionable_error(self) -> None:
        class BackendMissingRar(_FakeRarFile):
            def open(self, member: _FakeRarInfo) -> BytesIO:
                raise rarfile.RarCannotExec("no backend")

        BackendMissingRar.members = [_FakeRarInfo("listing.txt", b"title")]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "product.rar"
            archive.write_bytes(b"placeholder")
            with (
                patch("app.importers.service.rarfile.RarFile", BackendMissingRar),
                self.assertRaisesRegex(ValueError, "RAR_BACKEND_UNAVAILABLE"),
            ):
                import_archive(archive, root / "extracted")


if __name__ == "__main__":
    unittest.main()
