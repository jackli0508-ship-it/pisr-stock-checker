#!/usr/bin/env python3
"""Classify normalized storefront evidence with PISR's 50% stock rule."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


class StockError(RuntimeError):
    pass


def variant_key(variant: dict[str, Any]) -> str:
    identifier = variant.get("id")
    if identifier not in (None, ""):
        return f"id:{identifier}"
    options = variant.get("options")
    if isinstance(options, list) and options:
        return "options:" + "|".join(str(value).strip() for value in options)
    title = str(variant.get("title", "")).strip()
    if title:
        return f"title:{title}"
    raise StockError("Variant requires id, non-empty options, or title")


def unique_variants(variants: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(variants, list):
        return [], "variants is not a list"
    unique: dict[str, dict[str, Any]] = {}
    for variant in variants:
        if not isinstance(variant, dict):
            return [], "variant is not an object"
        try:
            key = variant_key(variant)
        except StockError as exc:
            return [], str(exc)
        available = variant.get("available")
        if not isinstance(available, bool):
            return [], f"variant {key} has no boolean availability"
        if key in unique and unique[key]["available"] != available:
            return [], f"variant {key} has conflicting availability"
        unique[key] = variant
    if not unique:
        return [], "no variants returned"
    return list(unique.values()), None


def official_not_found_methods(checks: Any) -> list[str]:
    if not isinstance(checks, list):
        return []
    methods = {
        str(check.get("method", "")).strip()
        for check in checks
        if isinstance(check, dict)
        and check.get("official") is True
        and check.get("result") == "not_found"
        and str(check.get("method", "")).strip()
    }
    return sorted(methods)


def base_result(product: dict[str, Any]) -> dict[str, Any]:
    name = str(product.get("product_name", "")).strip()
    if not name:
        raise StockError("Every product requires product_name")
    return {
        "product_name": name,
        "checked_url": product.get("checked_url"),
        "current_title": product.get("current_title"),
        "notes": product.get("notes", []),
    }


def classify_product(product: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    result = base_result(product)
    resolution = product.get("resolution")
    if resolution == "found":
        variants, error = unique_variants(product.get("variants"))
        if error:
            result["reason"] = error
            return "unconfirmed", result
        total = len(variants)
        unavailable = sum(1 for variant in variants if not variant["available"])
        result.update(
            {
                "total_variants": total,
                "unavailable_variants": unavailable,
                "unavailable_rate": unavailable / total,
                "unavailable_percent": round(unavailable * 100 / total, 2),
            }
        )
        category = "out_of_stock" if unavailable * 2 >= total else "available"
        return category, result
    if resolution == "not_found":
        methods = official_not_found_methods(product.get("not_found_checks"))
        result["not_found_methods"] = methods
        if len(methods) >= 2:
            return "delisted", result
        result["reason"] = "fewer than two official not-found checks"
        return "unconfirmed", result
    result["reason"] = str(product.get("reason") or "resolution is unconfirmed")
    return "unconfirmed", result


def classify(document: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise StockError("Input must be a JSON object")
    products = document.get("products")
    if not isinstance(products, list):
        raise StockError("Input requires a products list")
    buckets: dict[str, list[dict[str, Any]]] = {
        "available": [],
        "out_of_stock": [],
        "delisted": [],
        "unconfirmed": [],
    }
    for product in products:
        if not isinstance(product, dict):
            raise StockError("Each product must be an object")
        category, result = classify_product(product)
        buckets[category].append(result)
    return {
        "schema_version": "pisr.stock-classification.v1",
        "store_url": document.get("store_url"),
        "product_count": len(products),
        "counts": {name: len(values) for name, values in buckets.items()},
        **buckets,
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Classify PISR product stock evidence")
    result.add_argument("--input", required=True)
    result.add_argument("--output")
    return result


def main() -> None:
    args = parser().parse_args()
    source = Path(args.input).expanduser().resolve()
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
        result = classify(document)
    except (OSError, json.JSONDecodeError, StockError) as exc:
        raise SystemExit(f"Error: {exc}") from exc
    encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output = Path(args.output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
