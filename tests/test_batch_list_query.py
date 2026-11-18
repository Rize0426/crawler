from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from app.api.service import batch_summaries


class BatchSummaryQueryTests(unittest.TestCase):
    def test_summaries_use_one_owner_scoped_query_with_both_counts(self) -> None:
        batch_id = uuid4()
        batch = SimpleNamespace(
            id=batch_id,
            name="Owned batch",
            status="ready",
            platform="amazon",
            marketplace="us",
            language="en-US",
            template_key="amazon-us-v1",
            product_source="amazon",
            image_text_language="en",
            created_at=datetime.now(timezone.utc),
        )

        class Result:
            def all(self):
                return [(batch, 3, 7)]

        class Db:
            statements = []

            def execute(self, statement):
                self.statements.append(statement)
                return Result()

        db = Db()
        summaries = batch_summaries(db, "owner-1")

        self.assertEqual(len(db.statements), 1)
        sql = str(db.statements[0])
        self.assertIn("batches.owner_id", sql)
        self.assertIn("product_count", sql)
        self.assertIn("sku_count", sql)
        self.assertIn("LIMIT", sql)
        self.assertIn("OFFSET", sql)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0].id, batch_id)
        self.assertEqual(summaries[0].product_count, 3)
        self.assertEqual(summaries[0].sku_count, 7)


if __name__ == "__main__":
    unittest.main()
