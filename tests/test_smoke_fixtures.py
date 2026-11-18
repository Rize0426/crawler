from io import BytesIO
from unittest import TestCase

from PIL import Image

from app.api.validation import validate_product
from app.domain.contracts import AssetRole, InputAsset
from scripts.api_integration_smoke import build_draft
from scripts.smoke_support import sample_image


class SmokeFixtureTests(TestCase):
    def test_form_has_only_the_intended_missing_image_error_then_passes_after_upload(self):
        draft = build_draft()
        self.assertEqual([issue.code for issue in validate_product(draft)], ["IMAGE_REQUIRED"])
        draft.assets = [InputAsset(
            role=AssetRole.MAIN, path="test-only.png", filename="test-only.png",
            mime_type="image/png", width=128, height=128, sha256="0" * 64,
        )]
        self.assertEqual(validate_product(draft), [])

    def test_sample_upload_is_an_actual_decodable_image(self):
        with Image.open(BytesIO(sample_image())) as image:
            image.verify()
            self.assertEqual(image.format, "PNG")
