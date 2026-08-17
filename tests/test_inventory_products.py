import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "inventory_products.py"
SPEC = importlib.util.spec_from_file_location("inventory_products", SCRIPT)
assert SPEC and SPEC.loader
INVENTORY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INVENTORY)


class InventoryProductsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "Source Products"
        self.root.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_raw_and_prepared_products_are_inventoried_once(self) -> None:
        raw = self.root / "tops" / "【高】BRAND Raw Product"
        raw.mkdir(parents=True)
        (raw / "01.jpg").write_bytes(b"not-decoded-for-inventory")

        prepared = self.root / "bottoms" / "【中】BRAND Prepared Product"
        (prepared / "views").mkdir(parents=True)
        (prepared / "product-views.json").write_text(
            json.dumps({"product_name": "BRAND Prepared Product"}), encoding="utf-8"
        )
        (prepared / "views" / "01_product-front.jpg").write_bytes(b"image")

        result = INVENTORY.inventory(self.root.resolve())
        self.assertEqual(result["product_count"], 2)
        products = {item["product_name"]: item for item in result["products"]}
        self.assertEqual(products["BRAND Raw Product"]["priority"], "high")
        self.assertEqual(products["BRAND Raw Product"]["category"], "tops")
        self.assertEqual(products["BRAND Prepared Product"]["priority"], "medium")
        self.assertEqual(products["BRAND Prepared Product"]["category"], "bottoms")

    def test_duplicate_clean_names_are_disclosed(self) -> None:
        for category in ("tops", "bottoms"):
            product = self.root / category / "【低】BRAND Duplicate"
            product.mkdir(parents=True)
            (product / "01.png").write_bytes(b"image")
        result = INVENTORY.inventory(self.root.resolve())
        self.assertEqual(len(result["duplicate_names"]), 1)
        self.assertEqual(result["duplicate_names"][0]["product_name"], "BRAND Duplicate")

    def test_semantic_views_folder_without_manifest_is_still_inventoried(self) -> None:
        product = self.root / "accessories" / "BRAND Incomplete Package"
        (product / "views").mkdir(parents=True)
        (product / "views" / "01_product-front.webp").write_bytes(b"image")
        result = INVENTORY.inventory(self.root.resolve())
        self.assertEqual(result["product_count"], 1)
        self.assertEqual(result["products"][0]["product_name"], "BRAND Incomplete Package")

    def test_output_inside_source_products_is_detected(self) -> None:
        self.assertTrue(
            INVENTORY.is_inside(
                self.root / "inventory.json",
                self.root,
            )
        )


if __name__ == "__main__":
    unittest.main()
