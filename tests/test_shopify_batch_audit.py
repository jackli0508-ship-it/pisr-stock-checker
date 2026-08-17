import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "shopify_batch_audit.py"
SPEC = importlib.util.spec_from_file_location("shopify_batch_audit", SCRIPT)
assert SPEC and SPEC.loader
AUDIT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = AUDIT
SPEC.loader.exec_module(AUDIT)


class FakeClient:
    base_url = "https://store.example"

    def url(self, route, params=None):
        return self.base_url + "/" + route.lstrip("/")

    def search(self, query):
        if query == "BRAND Found Pants":
            return {
                "ok": True,
                "products": [
                    {
                        "title": "BRAND Found Pants",
                        "handle": "brand-found-pants",
                        "image": "https://cdn.example/found.jpg",
                    }
                ],
            }
        return {"ok": True, "products": []}

    def product(self, handle):
        if handle == "brand-found-pants":
            return {
                "ok": True,
                "method": "product-js",
                "product": {
                    "title": "BRAND Found Pants",
                    "handle": handle,
                    "variants": [
                        {"id": 1, "title": "S", "option1": "S", "available": True},
                        {"id": 2, "title": "M", "option1": "M", "available": False},
                    ],
                },
            }
        return {
            "ok": False,
            "technical": False,
            "status": 404,
            "error": "not found",
        }


class FakeCatalogClient(FakeClient):
    request_interval = 0.0
    stats = {"requests": 1, "retries": 0, "rate_limits": 0, "bot_challenges": 0}

    def catalog_page(self, page, limit=250):
        if page == 1:
            return {
                "ok": True,
                "products": [
                    {
                        "title": "BRAND Catalog Pants",
                        "handle": "brand-catalog-pants",
                        "images": [],
                        "variants": [
                            {"id": 10, "title": "S", "option1": "S", "available": False},
                            {"id": 11, "title": "M", "option1": "M", "available": False},
                        ],
                    }
                ],
            }
        return {"ok": True, "products": []}


class FakeBlockedCatalogClient(FakeCatalogClient):
    def __init__(self):
        self.search_calls = 0

    def catalog_page(self, page, limit=250):
        return {"ok": False, "technical": True, "status": 429, "error": "HTTP 429"}

    def search(self, query):
        self.search_calls += 1
        return super().search(query)


class ShopifyBatchAuditTests(unittest.TestCase):
    def test_exact_and_color_suffix_candidates_resolve(self):
        candidates = [
            {"title": "BRAND Jacket", "handle": "brand-jacket", "image": None},
            {"title": "BRAND Other Jacket", "handle": "other", "image": None},
        ]
        exact = AUDIT.select_candidates("BRAND Jacket", candidates)
        self.assertEqual([item["handle"] for item in exact], ["brand-jacket"])
        suffix = AUDIT.select_candidates("BRAND Jacket Black", candidates)
        self.assertEqual([item["handle"] for item in suffix], ["brand-jacket"])

    def test_normalize_variants_preserves_all_color_size_skus(self):
        product = {
            "variants": [
                {
                    "id": 1,
                    "title": "S / Red",
                    "option1": "S",
                    "option2": "Red",
                    "available": True,
                },
                {
                    "id": 2,
                    "title": "S / Black",
                    "option1": "S",
                    "option2": "Black",
                    "available": False,
                },
            ]
        }
        variants = AUDIT.normalize_variants(product)
        self.assertEqual(len(variants), 2)
        self.assertEqual(variants[1]["options"], ["S", "Black"])

    def test_duplicate_title_uses_source_original_filename(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "product-views.json").write_text(
                json.dumps(
                    {
                        "views": [
                            {"original_filename": "matching-image_abc123.jpg"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            source = {"source_path": str(folder)}
            candidates = [
                {
                    "title": "BRAND Product",
                    "handle": "first",
                    "image": "https://cdn.example/other.jpg",
                },
                {
                    "title": "BRAND Product",
                    "handle": "second",
                    "image": "https://cdn.example/matching-image_abc123.jpg",
                },
            ]
            fetched = {
                "first": {
                    "ok": True,
                    "product": {
                        "variants": [{"title": "S", "available": True}]
                    },
                },
                "second": {
                    "ok": True,
                    "product": {
                        "variants": [{"title": "S", "available": False}]
                    },
                },
            }
            selected, notes = AUDIT.choose_candidate(source, candidates, fetched)
            self.assertEqual(selected["handle"], "second")
            self.assertIn("source image filename", notes[0])

    def test_product_html_trackbee_fallback(self):
        payload = {
            "title": "BRAND Product",
            "variants": [{"id": 1, "title": "S", "available": True}],
        }
        html = "<script>window.trackbeeProduct = " + json.dumps(payload) + ";</script>"
        parsed = AUDIT.parse_product_html(html, "brand-product")
        self.assertEqual(parsed["title"], "BRAND Product")
        self.assertTrue(parsed["variants"][0]["available"])

    def test_audit_fast_path_and_delisted_two_path_evidence(self):
        inventory = {
            "source_products": "/tmp/source-products-fixture",
            "products": [
                {
                    "product_name": "BRAND Found Pants",
                    "source_path": "/tmp/source-products-fixture/found",
                },
                {
                    "product_name": "BRAND Missing Pants",
                    "source_path": "/tmp/source-products-fixture/missing",
                },
            ],
        }
        cache = {
            "schema_version": "pisr.stock-handle-cache.v1",
            "store_url": FakeClient.base_url,
            "entries": {},
        }
        evidence, updated_cache = AUDIT.audit(inventory, FakeClient(), 4, cache)
        result = AUDIT.CLASSIFIER.classify(evidence)
        self.assertEqual(result["counts"]["out_of_stock"], 1)
        self.assertEqual(result["counts"]["delisted"], 1)
        self.assertEqual(
            updated_cache["entries"]["BRAND Found Pants"]["handle"],
            "brand-found-pants",
        )

    def test_large_batch_catalog_mode_uses_catalog_variants(self):
        inventory = {
            "source_products": "/tmp/source-products-fixture",
            "products": [
                {
                    "product_name": "BRAND Catalog Pants",
                    "source_path": "/tmp/source-products-fixture/catalog",
                }
            ],
        }
        cache = {
            "schema_version": "pisr.stock-handle-cache.v1",
            "store_url": FakeCatalogClient.base_url,
            "entries": {},
        }
        evidence, _ = AUDIT.audit(
            inventory, FakeCatalogClient(), 4, cache, catalog_threshold=1
        )
        result = AUDIT.CLASSIFIER.classify(evidence)
        self.assertEqual(evidence["audit_meta"]["mode"], "catalog")
        self.assertEqual(result["counts"]["out_of_stock"], 1)

    def test_blocked_catalog_does_not_fan_out_per_product(self):
        inventory = {
            "source_products": "/tmp/source-products-fixture",
            "products": [
                {
                    "product_name": "BRAND Catalog Pants",
                    "source_path": "/tmp/source-products-fixture/catalog",
                }
            ],
        }
        cache = {
            "schema_version": "pisr.stock-handle-cache.v1",
            "store_url": FakeBlockedCatalogClient.base_url,
            "entries": {},
        }
        client = FakeBlockedCatalogClient()
        evidence, _ = AUDIT.audit(
            inventory, client, 4, cache, catalog_threshold=1
        )
        result = AUDIT.CLASSIFIER.classify(evidence)
        self.assertEqual(evidence["audit_meta"]["mode"], "catalog-blocked")
        self.assertEqual(result["counts"]["unconfirmed"], 1)
        self.assertEqual(client.search_calls, 0)


if __name__ == "__main__":
    unittest.main()
