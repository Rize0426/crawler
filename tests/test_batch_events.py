"""Batch event streams release database connections between snapshots."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from app.api import batch_workflow_routes as routes
from app.domain.contracts import BatchStatus


class BatchEventTests(IsolatedAsyncioTestCase):
    async def test_connection_is_released_before_yield_and_sleep(self):
        state = {"checked_out": False, "reads": 0, "waits": 0}

        def owned(*_args):
            state["checked_out"] = True

        def release():
            state["checked_out"] = False

        def detail(*_args):
            state["checked_out"] = True
            state["reads"] += 1
            return SimpleNamespace(
                status=BatchStatus.RUNNING if state["reads"] < 3 else BatchStatus.COMPLETED,
                model_dump_json=lambda: str(min(state["reads"], 2)),
            )

        async def wait(_seconds):
            self.assertFalse(state["checked_out"])
            state["waits"] += 1

        db = SimpleNamespace(rollback=release, expire_all=lambda: None)
        with patch.object(routes, "_owned_batch", side_effect=owned), patch.object(
            routes, "batch_detail", side_effect=detail,
        ), patch.object(routes.asyncio, "sleep", side_effect=wait):
            response = await routes.batch_events(uuid4(), db, "owner")
            self.assertFalse(state["checked_out"])
            self.assertIn("data: 1", await anext(response.body_iterator))
            self.assertFalse(state["checked_out"])
            self.assertIn("data: 2", await anext(response.body_iterator))
            self.assertFalse(state["checked_out"])
            with self.assertRaises(StopAsyncIteration):
                await anext(response.body_iterator)
            self.assertEqual(state["waits"], 2)
            self.assertFalse(state["checked_out"])
