#!/usr/bin/env python3
"""Inventory PISR Source Products folders without modifying them."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
from typing import Any


IMAGE_EXTENSIONS = {".avif", ".jpeg", ".jpg", ".png", ".webp"}
RESERVED_DIRECTORIES = {"_derived", "views", "run", "results"}
PRIORITY_PATTERN = re.compile(r"^\s*【(?P<priority>[高中低])】\s*")
PRIORITY_MAP = {"高": "high", "中": "medium", "低": "low"}


class InventoryError(RuntimeError):
    pass


def is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def clean_product_name(folder_name: str) -> tuple[str, str | None]:
    match = PRIORITY_PATTERN.match(folder_name)
    if not match:
        return folder_name.strip(), None
    clean = folder_name[match.end() :].strip()
    return clean, PRIORITY_MAP[match.group("priority")]


def direct_images(folder: Path) -> list[Path]:
    return sorted(
        item
        for item in folder.iterdir()
        if item.is_file() and item.suffix.lower() in IMAGE_EXTENSIONS
    )


def has_semantic_views(folder: Path) -> bool:
    views = folder / "views"
    if not views.is_dir():
        return False
    return any(
        item.is_file() and item.suffix.lower() in IMAGE_EXTENSIONS
        for item in views.iterdir()
    )


def product_directories(root: Path) -> list[Path]:
    found: list[Path] = []
    pending = [root]
    while pending:
        folder = pending.pop()
        if folder.name.startswith(".") or folder.name in RESERVED_DIRECTORIES:
            continue
        children = sorted(
            item
            for item in folder.iterdir()
            if item.is_dir()
            and not item.name.startswith(".")
            and item.name not in RESERVED_DIRECTORIES
        )
        has_manifest = (folder / "product-views.json").is_file()
        is_raw_leaf = bool(direct_images(folder)) and not children
        if folder != root and (has_manifest or has_semantic_views(folder) or is_raw_leaf):
            found.append(folder)
            continue
        pending.extend(reversed(children))
    return sorted(found)


def inventory(root: Path) -> dict[str, Any]:
    folders = product_directories(root)
    products: list[dict[str, Any]] = []
    for folder in folders:
        relative = folder.relative_to(root)
        name, priority = clean_product_name(folder.name)
        if not name:
            raise InventoryError(f"Empty product name after priority marker: {folder}")
        category = "/".join(relative.parts[:-1]) or None
        digest = hashlib.sha1(str(relative).encode("utf-8")).hexdigest()[:12]
        products.append(
            {
                "product_id": f"product-{digest}",
                "product_name": name,
                "folder_name": folder.name,
                "priority": priority,
                "category": category,
                "relative_path": str(relative),
                "source_path": str(folder),
            }
        )
    names: dict[str, list[str]] = {}
    for product in products:
        names.setdefault(product["product_name"], []).append(product["relative_path"])
    duplicates = [
        {"product_name": name, "paths": paths}
        for name, paths in sorted(names.items())
        if len(paths) > 1
    ]
    return {
        "schema_version": "pisr.stock-inventory.v1",
        "source_products": str(root),
        "product_count": len(products),
        "products": products,
        "duplicate_names": duplicates,
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Inventory a PISR Source Products folder")
    result.add_argument("--source-products", required=True)
    result.add_argument("--output")
    return result


def main() -> None:
    args = parser().parse_args()
    root = Path(args.source_products).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Source Products folder not found: {root}")
    result = inventory(root)
    encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output = Path(args.output).expanduser().resolve()
        if is_inside(output, root):
            raise SystemExit("Refusing to write inventory inside Source Products")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
