import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "classify_stock.py"
SPEC = importlib.util.spec_from_file_location("classify_stock", SCRIPT)
assert SPEC and SPEC.loader
STOCK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STOCK)


def variants(states: list[bool]) -> list[dict]:
    return [
        {"id": index, "title": f"Variant {index}", "available": state}
        for index, state in enumerate(states, start=1)
    ]


class ClassifyStockTests(unittest.TestCase):
    def test_exactly_half_unavailable_is_out_of_stock(self) -> None:
        category, result = STOCK.classify_product(
            {
                "product_name": "BRAND Half",
                "resolution": "found",
                "variants": variants([True, True, False, False]),
            }
        )
        self.assertEqual(category, "out_of_stock")
        self.assertEqual(result["unavailable_percent"], 50.0)

    def test_less_than_half_unavailable_is_available(self) -> None:
        category, _ = STOCK.classify_product(
            {
                "product_name": "BRAND Available",
                "resolution": "found",
                "variants": variants([True, True, True, False]),
            }
        )
        self.assertEqual(category, "available")

    def test_fully_sold_out_found_product_is_not_delisted(self) -> None:
        category, result = STOCK.classify_product(
            {
                "product_name": "BRAND Sold Out",
                "resolution": "found",
                "variants": variants([False]),
            }
        )
        self.assertEqual(category, "out_of_stock")
        self.assertEqual(result["unavailable_percent"], 100.0)

    def test_delisted_requires_two_official_methods(self) -> None:
        base = {
            "product_name": "BRAND Missing",
            "resolution": "not_found",
            "not_found_checks": [
                {"method": "store_search", "result": "not_found", "official": True}
            ],
        }
        self.assertEqual(STOCK.classify_product(base)[0], "unconfirmed")
        base["not_found_checks"].append(
            {"method": "product_sitemap", "result": "not_found", "official": True}
        )
        self.assertEqual(STOCK.classify_product(base)[0], "delisted")

    def test_duplicate_variant_ids_do_not_inflate_denominator(self) -> None:
        category, result = STOCK.classify_product(
            {
                "product_name": "BRAND Duplicate Variant",
                "resolution": "found",
                "variants": [
                    {"id": 1, "title": "S", "available": True},
                    {"id": 1, "title": "S", "available": True},
                    {"id": 2, "title": "M", "available": False},
                ],
            }
        )
        self.assertEqual(category, "out_of_stock")
        self.assertEqual(result["total_variants"], 2)

    def test_conflicting_duplicate_variant_is_unconfirmed(self) -> None:
        category, result = STOCK.classify_product(
            {
                "product_name": "BRAND Conflict",
                "resolution": "found",
                "variants": [
                    {"id": 1, "title": "S", "available": True},
                    {"id": 1, "title": "S", "available": False},
                ],
            }
        )
        self.assertEqual(category, "unconfirmed")
        self.assertIn("conflicting availability", result["reason"])


if __name__ == "__main__":
    unittest.main()
