"""Reference selection stays deterministic and usable under partial network failures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

from app.io_utils import save_json
from app.product_sources import ProductSourceKind
from app.product_sources.amazon import cli, collector
from app.vision import image_download, reference_download, reference_service
from app.pipeline import ranking
from app.single_image_generation import workflow
from app.vision.contracts import ExternalReferenceUnavailable


def image_payload(index=0):
    image = Image.new("RGB", (320, 320), "white")
    draw = ImageDraw.Draw(image)
    if index == 0:
        draw.rectangle((0, 0, 159, 319), fill="black")
    elif index == 1:
        draw.rectangle((0, 0, 319, 159), fill="black")
    else:
        draw.rectangle((80, 80, 239, 239), fill="black")
    stream = BytesIO()
    image.save(stream, format="JPEG")
    return stream.getvalue()


def review(index, score):
    return {
        "candidate_index": index, "semantic_score": score,
        "category_match": score, "structure_match": score, "appearance_match": score,
        "same_product_type": True, "reference_usable": True, "hard_conflict": False,
    }


class ReferenceOptimizationTests(unittest.TestCase):
    def test_mixed_gallery_images_are_rejected_and_replaced_without_losing_top1(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / f"{index}.jpg" for index in range(4)]
            for index, path in enumerate(paths):
                path.write_bytes(image_payload(index % 3))
            # Keep the replacement visually distinct from the anchor and retained detail.
            Image.new("RGB", (320, 320), "black").save(paths[3])
            urls = [f"https://example.test/{index}.jpg" for index in range(4)]
            top = {"id": "A", "image_urls": urls, "_reference_verified_image": {
                "file": str(paths[0]), "url": urls[0], "candidate_id": "A",
            }}

            def result(indices):
                return {
                    "downloaded": [str(paths[index]) for index in indices],
                    "accepted": [{"file": str(paths[index]), "url": urls[index]} for index in indices],
                    "failures": [],
                }

            downloader = MagicMock(side_effect=[result([0, 1, 2]), result([0, 3])])
            reviewer = MagicMock(side_effect=[
                {"candidates": [
                    {**review(1, 0.1), "reference_usable": False, "hard_conflict": True},
                    review(2, 0.9),
                ]},
                {"candidates": [review(1, 0.9)]},
            ])
            selected = reference_download.download_reference_candidates(
                top, root / "download", download_one=downloader, supplement_reviewer=reviewer,
            )
            self.assertEqual(selected, [paths[0], paths[2], paths[3]])
            self.assertEqual(downloader.call_args_list[1].args[0]["image_urls"], [urls[3]])
            audit = json.loads((root / "reference_downloads.json").read_text())
            self.assertEqual(audit["valid_external_image_count"], 3)
            self.assertEqual(len(audit["attempted_candidates"][0]["supplement_semantic_reviews"]), 2)

    def test_supplement_review_outage_preserves_only_the_verified_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / f"{index}.jpg" for index in range(2)]
            for index, path in enumerate(paths):
                path.write_bytes(image_payload(index))
            top = {"id": "A", "_reference_verified_image": {
                "file": str(paths[0]), "url": "https://example.test/main.jpg", "candidate_id": "A",
            }}
            downloader = MagicMock(return_value={
                "downloaded": [str(path) for path in paths],
                "accepted": [{"file": str(path)} for path in paths], "failures": [],
            })
            selected = reference_download.download_reference_candidates(
                top, root / "download", download_one=downloader,
                supplement_reviewer=MagicMock(side_effect=OSError("vision unavailable")),
            )
            self.assertEqual(selected, [paths[0]])
            downloader.assert_called_once()

    def test_ranking_selection_and_final_reference_share_original_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            url = "https://m.media-amazon.com/images/I/example._AC_UL320_.jpg"
            with patch.object(
                reference_download, "_download_reference_payload", return_value=(image_payload(), 1),
            ) as fetch:
                self.assertIsNotNone(ranking.download_image_features(
                    url, cache_dir=root / ".reference_image_cache",
                ))
                top = reference_download.select_top_candidate_by_thumbnail(
                    [{"id": "A", "image_urls": [url]}], [], root / "thumbnails",
                )
                paths = reference_download.download_reference_candidates(top, root / "references")
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0], "https://m.media-amazon.com/images/I/example.jpg")
            self.assertEqual(len(paths), 1)
            self.assertTrue(paths[0].is_file())

    def test_detail_adapter_cannot_erase_verified_image_or_payload_cache(self):
        before = {
            "id": "A",
            "_reference_verified_image": {"file": "reviewed.jpg", "candidate_id": "A"},
            "_reference_image_cache": "cache",
        }
        after = workflow._merge_enriched_candidates([before], [{"id": "A", "description": "details"}])[0]
        self.assertEqual(after["_reference_verified_image"], before["_reference_verified_image"])
        self.assertEqual(after["_reference_image_cache"], before["_reference_image_cache"])

    def test_browser_can_repair_same_product_with_a_new_image_url(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = {"id": "A", "title": "Model", "image_urls": ["https://example.test/expired.jpg"]}
            refreshed = {"id": "A", "title": "Model", "image_urls": ["https://example.test/current.jpg"]}
            selector = MagicMock(side_effect=[ExternalReferenceUnavailable("no image"), refreshed])
            with patch.object(
                reference_service, "run_browser_collection", return_value=([refreshed], {}),
            ) as browser:
                selected = reference_service.select_reference_top(
                    [original], [], root / "thumbnails", source="amazon",
                    intent={"core_queries": ("model",)}, semantic_reviewer=None, selector=selector,
                )
            self.assertEqual(selected["image_urls"], refreshed["image_urls"])
            browser.assert_called_once()
            self.assertEqual(selector.call_count, 2)

    def test_parallel_thumbnail_completion_does_not_change_candidate_indices_or_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            barrier = threading.Barrier(3)
            completion = []
            candidates = [
                {"id": str(index), "title": "Model", "image_urls": [f"https://example.test/{index}.jpg"]}
                for index in range(3)
            ]

            def download(candidate, destination, _source):
                barrier.wait(timeout=3)
                if candidate["id"] == "0":
                    time.sleep(0.08)
                destination.mkdir(parents=True, exist_ok=True)
                path = destination / "image.jpg"
                path.write_bytes(image_payload())
                completion.append(candidate["id"])
                return {
                    "downloaded": [str(path)],
                    "accepted": [{"file": str(path), "url": candidate["image_urls"][0]}],
                }

            def semantic(records):
                self.assertEqual([item["candidate_id"] for item in records], ["0", "1", "2"])
                self.assertEqual([item["candidate_index"] for item in records], [1, 2, 3])
                return {"candidates": [review(1, 0.95), review(2, 0.8), review(3, 0.7)]}

            selected = reference_download.select_top_candidate_by_thumbnail(
                candidates, [], root / "thumbnails", download_one=download, semantic_reviewer=semantic,
            )
            self.assertNotEqual(completion[0], "0")
            self.assertEqual(selected["id"], "0")
            self.assertTrue(Path(selected["_reference_verified_image"]["file"]).is_file())

    def test_bad_first_url_is_repaired_before_semantic_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "valid.jpg"
            image.write_bytes(image_payload())
            candidate = {"id": "A", "image_urls": ["https://example.test/bad.jpg", "https://example.test/good.jpg"]}

            def download(raw, _destination, _source):
                url = raw["image_urls"][0]
                return {
                    "downloaded": [] if url.endswith("bad.jpg") else [str(image)],
                    "accepted": [{"file": str(image), "url": url}], "failures": [],
                }

            selected = reference_download.select_top_candidate_by_thumbnail(
                [candidate], [], root / "thumbnails", download_one=download,
            )
            self.assertEqual(selected["_reference_verified_image"]["url"], candidate["image_urls"][1])

    def test_all_below_absolute_gate_still_selects_best_available_with_a_real_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "image.jpg"
            path.write_bytes(image_payload())
            candidates = [{"id": str(index), "image_urls": [f"https://example.test/{index}.jpg"]} for index in range(2)]

            def download(candidate, *_args):
                return {
                    "downloaded": [str(path)],
                    "accepted": [{"file": str(path), "url": candidate["image_urls"][0]}],
                }

            selected = reference_download.select_top_candidate_by_thumbnail(
                candidates, [path], root / "thumbs", download_one=download,
                semantic_reviewer=lambda records: {"candidates": [review(1, 0.3), review(2, 0.5)]},
                require_semantic_review=True,
            )
            self.assertEqual(selected["id"], "1")
            self.assertEqual(selected["_top1_selection_mode"], "thumbnail_semantic_best_available_degraded")

    def test_download_failure_keeps_reviewed_top1_image_without_switching_products(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "reviewed.jpg"
            image.write_bytes(image_payload())
            top = {
                "id": "WINNER", "image_urls": ["https://example.test/winner.jpg"],
                "_reference_verified_image": {
                    "candidate_id": "WINNER", "file": str(image), "url": "https://example.test/winner.jpg",
                },
                "_reference_candidate_pool": [{"id": "OTHER"}],
            }
            with patch.object(reference_download, "download_single_reference_candidate", side_effect=OSError("offline")):
                paths = reference_download.download_reference_candidates(top, root / "references")
            self.assertEqual(paths, [image.resolve()])
            audit = json.loads((root / "reference_downloads.json").read_text())
            self.assertEqual(audit["top1_candidate_id"], "WINNER")
            self.assertEqual(audit["valid_external_image_count"], 1)
            self.assertEqual(top["_reference_selected_images"][0]["candidate_id"], "WINNER")

    def test_payload_cache_coalesces_parallel_requests_and_refetches_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fetch = MagicMock(return_value=(image_payload(), 1))
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(
                    lambda _: image_download.cached_image_payload("https://example.test/a.jpg", root, fetch),
                    range(4),
                ))
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(sum(result[2] for result in results), 3)
            next(root.glob("*.image")).write_bytes(b"corrupt")
            image_download.cached_image_payload("https://example.test/a.jpg", root, fetch)
            self.assertEqual(fetch.call_count, 2)
            image_download.cached_image_payload("https://example.test/a._small_.jpg", root, fetch)
            self.assertEqual(fetch.call_count, 3)

    def test_first_three_distinct_images_stop_download_but_duplicates_do_not_count(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = {"id": "A", "image_urls": [f"https://example.test/{index}.jpg" for index in range(9)]}
            with patch.object(
                reference_download, "_download_reference_payload",
                side_effect=[(image_payload(0), 1), (image_payload(0), 1), (image_payload(1), 1), (image_payload(2), 1)],
            ) as fetch:
                audit = reference_download.download_single_reference_candidate(
                    candidate, Path(directory) / "references", ProductSourceKind.AMAZON,
                )
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(len(audit["downloaded"]), 3)
            self.assertEqual(len(audit["failures"]), 1)

    def test_detail_enrichment_uses_semantic_winner_and_retains_verified_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "winner.jpg"
            image.write_bytes(image_payload())
            pool = [
                {"id": "PUBLIC", "title": "Model", "image_urls": ["https://example.test/public.jpg"]},
                {"id": "SEMANTIC", "title": "Model", "url": "https://example.test/product",
                 "image_urls": ["https://example.test/winner.jpg"]},
            ]
            save_json(root / "pool.json", pool)
            winner = {
                **pool[1],
                "_reference_verified_image": {"file": str(image), "url": pool[1]["image_urls"][0], "candidate_id": "SEMANTIC"},
            }

            def download(raw, *_args, **_kwargs):
                self.assertEqual(raw["_reference_verified_image"], winner["_reference_verified_image"])
                raw["_reference_selected_images"] = [{
                    "file": str(image), "url": pool[1]["image_urls"][0], "candidate_id": "SEMANTIC",
                }]
                return [image]

            with patch.object(
                reference_service, "select_top_candidate_by_thumbnail", return_value=winner,
            ), patch.object(
                reference_service, "enrich_top1_details",
                return_value=({**pool[1], "description": "enriched"}, {}, {}, None),
            ) as detail, patch.object(
                reference_service, "download_reference_candidates", side_effect=download,
            ), patch(
                "app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext(),
            ):
                paths = reference_service.ensure_generation_references(
                    explicit_paths=[], candidate_file=root / "pool.json", destination=root,
                    config={"AIHUB_IMAGE_BASE_URL": "https://example.test", "AIHUB_IMAGE_API_KEY": "test"},
                    input_images=[image],
                )
            self.assertEqual(detail.call_args.args[0]["id"], "SEMANTIC")
            self.assertEqual(paths, [image])
            self.assertEqual(json.loads((root / "top1.json").read_text())["asin"], "SEMANTIC")

    def test_child_timeout_retains_partial_candidates_but_never_reuses_previous_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_json(root / "browser_search_products.json", [{"id": "STALE"}])

            def child(*_args, **_kwargs):
                self.assertFalse((root / "browser_search_products.json").exists())
                save_json(root / "browser_search_products.json", [{"id": "CURRENT"}])
                save_json(root / "browser_search_audit.json", {"attempted_page_count": 1})
                raise subprocess.TimeoutExpired("collector", 150)

            with patch.object(cli.subprocess, "run", side_effect=child):
                records, audit = cli.run_browser_collection(root, ["model"])
            self.assertEqual(records, [{"id": "CURRENT"}])
            self.assertTrue(audit["subprocess_timeout"])
            self.assertEqual(audit["stop_reason"], "subprocess_time_budget_reached")

    def test_shared_download_slots_are_released_after_transfer_errors(self):
        for redis_offline in (False, True):
            with self.subTest(redis_offline=redis_offline):
                client = MagicMock()
                lock = threading.Lock()
                held = {}
                active = 0
                maximum = 0

                def acquire(key, token, **_kwargs):
                    with lock:
                        if key in held:
                            return False
                        held[key] = token
                        return True

                def release(_script, _count, key, token):
                    with lock:
                        if held.get(key) == token:
                            held.pop(key)

                client.set.side_effect = acquire
                client.eval.side_effect = release

                def download(_):
                    nonlocal active, maximum
                    try:
                        with image_download.image_download_slot(wait_seconds=3):
                            with lock:
                                active += 1
                                maximum = max(maximum, active)
                            try:
                                time.sleep(0.02)
                                raise OSError("transfer failed")
                            finally:
                                with lock:
                                    active -= 1
                    except OSError:
                        pass

                with patch("redis.Redis.from_url", **(
                    {"side_effect": OSError("offline")} if redis_offline else {"return_value": client}
                )):
                    with ThreadPoolExecutor(max_workers=8) as executor:
                        list(executor.map(download, range(12)))
                self.assertLessEqual(maximum, image_download.DOWNLOAD_CONCURRENCY)
                self.assertEqual(active, 0)
                self.assertEqual(held, {})


if __name__ == "__main__":
    unittest.main()
