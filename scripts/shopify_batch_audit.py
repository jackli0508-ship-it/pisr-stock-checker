#!/usr/bin/env python3
"""Run a concurrent, read-only Shopify stock audit for PISR products."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
import importlib.util
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


SCRIPT_DIR = Path(__file__).resolve().parent
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36"
)
BOT_MARKERS = (
    "verifying your connection",
    "captcha",
    "cf-chl-",
    "access denied",
)


class AuditError(RuntimeError):
    pass


def load_sibling_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / filename)
    if not spec or not spec.loader:
        raise AuditError(f"Cannot load {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


INVENTORY = load_sibling_module("pisr_stock_inventory", "inventory_products.py")
CLASSIFIER = load_sibling_module("pisr_stock_classifier", "classify_stock.py")


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", normalized.lower())


def title_words(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.findall(r"[a-z0-9]+", normalized.lower())


def shopify_slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")


def distinctive_query(product_name: str) -> str:
    words = title_words(product_name)
    if len(words) <= 4:
        return product_name
    brand = words[0]
    stop = {
        "black",
        "blue",
        "brown",
        "green",
        "orange",
        "purple",
        "red",
        "white",
        "yellow",
        "the",
        "and",
        "with",
    }
    distinctive = sorted(
        {word for word in words[1:] if word not in stop},
        key=lambda word: (-len(word), words.index(word)),
    )[:3]
    return " ".join([brand, *distinctive])


def is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def atomic_write_json(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def parallel_map(
    items: Iterable[Any], worker: Callable[[Any], Any], max_workers: int
) -> dict[Any, Any]:
    item_list = list(items)
    if not item_list:
        return {}
    results: dict[Any, Any] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        pending = {executor.submit(worker, item): item for item in item_list}
        for future in as_completed(pending):
            item = pending[future]
            try:
                results[item] = future.result()
            except Exception as exc:  # Keep one product failure from aborting the batch.
                results[item] = {
                    "ok": False,
                    "technical": True,
                    "status": None,
                    "error": f"worker failure: {exc}",
                }
    return results


class ShopifyClient:
    def __init__(
        self,
        store_url: str,
        timeout: float = 15.0,
        retries: int = 3,
        request_interval: float = 0.2,
        transport: str = "auto",
    ) -> None:
        parsed = urlparse(store_url if "://" in store_url else "https://" + store_url)
        if not parsed.netloc:
            raise AuditError(f"Invalid store URL: {store_url}")
        base_path = parsed.path.rstrip("/")
        self.base_url = f"{parsed.scheme or 'https'}://{parsed.netloc}{base_path}"
        self.origin = f"{parsed.scheme or 'https'}://{parsed.netloc}"
        self.host = parsed.netloc.lower()
        self.timeout = timeout
        self.retries = retries
        self.request_interval = request_interval
        if transport not in {"auto", "curl", "urllib"}:
            raise AuditError(f"Unsupported transport: {transport}")
        self.transport = (
            "curl" if transport == "auto" and shutil.which("curl") else transport
        )
        if self.transport == "auto":
            self.transport = "urllib"
        if self.transport == "curl" and not shutil.which("curl"):
            raise AuditError("curl transport requested but curl is unavailable")
        self._schedule_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0
        self.stats = {
            "requests": 0,
            "retries": 0,
            "rate_limits": 0,
            "bot_challenges": 0,
        }

    def _wait_for_slot(self) -> None:
        with self._schedule_lock:
            now = time.monotonic()
            ready_at = max(self._next_request_at, self._cooldown_until)
            if ready_at > now:
                time.sleep(ready_at - now)
            self._next_request_at = time.monotonic() + self.request_interval

    def _cooldown(self, seconds: float) -> None:
        with self._schedule_lock:
            self._cooldown_until = max(
                self._cooldown_until, time.monotonic() + max(0.0, seconds)
            )

    def _increment(self, key: str) -> None:
        with self._stats_lock:
            self.stats[key] += 1

    def url(self, route: str, params: dict[str, str] | None = None) -> str:
        target = self.base_url + "/" + route.lstrip("/")
        if params:
            target += "?" + urlencode(params)
        return target

    def _curl_once(self, target: str) -> dict[str, Any]:
        marker = "__PISR_HTTP_META__"
        command = [
            "curl",
            "--location",
            "--silent",
            "--show-error",
            "--max-time",
            str(self.timeout),
            "--header",
            f"User-Agent: {USER_AGENT}",
            "--header",
            "Accept: application/json,text/html;q=0.9,*/*;q=0.8",
            "--write-out",
            f"\n{marker}%{{http_code}}\t%{{url_effective}}",
            target,
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=self.timeout + 5.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "status": None,
                "url": target,
                "text": "",
                "error": str(exc),
            }
        output = completed.stdout.decode("utf-8", errors="replace")
        body, separator, metadata = output.rpartition("\n" + marker)
        if not separator:
            return {
                "status": None,
                "url": target,
                "text": output,
                "error": completed.stderr.decode("utf-8", errors="replace").strip()
                or f"curl exited {completed.returncode}",
            }
        status_text, _, effective_url = metadata.partition("\t")
        try:
            status = int(status_text)
        except ValueError:
            status = None
        return {
            "status": status,
            "url": effective_url.strip() or target,
            "text": body,
            "error": completed.stderr.decode("utf-8", errors="replace").strip()
            if completed.returncode
            else None,
        }

    def _urllib_once(self, target: str) -> dict[str, Any]:
        try:
            request = Request(
                target,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
                },
            )
            with urlopen(request, timeout=self.timeout) as response:
                return {
                    "status": response.status,
                    "url": response.geturl(),
                    "text": response.read().decode("utf-8", errors="replace"),
                    "error": None,
                }
        except HTTPError as exc:
            return {
                "status": exc.code,
                "url": exc.geturl(),
                "text": exc.read().decode("utf-8", errors="replace"),
                "error": f"HTTP {exc.code}",
            }
        except (URLError, TimeoutError, OSError) as exc:
            return {"status": None, "url": target, "text": "", "error": str(exc)}

    def request(self, route: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        target = self.url(route, params)
        last: dict[str, Any] | None = None
        for attempt in range(self.retries + 1):
            self._wait_for_slot()
            self._increment("requests")
            if attempt:
                self._increment("retries")
            raw = self._curl_once(target) if self.transport == "curl" else self._urllib_once(target)
            status = raw.get("status")
            body = raw.get("text", "")
            lowered = body[:12000].lower()
            if any(marker in lowered for marker in BOT_MARKERS):
                self._increment("bot_challenges")
                self._cooldown(2.5 * (attempt + 1))
                last = {
                    "ok": False,
                    "technical": True,
                    "status": status,
                    "url": raw.get("url", target),
                    "error": "storefront bot challenge",
                    "text": body,
                }
            elif isinstance(status, int) and 200 <= status < 400:
                return {
                    "ok": True,
                    "technical": False,
                    "status": status,
                    "url": raw.get("url", target),
                    "text": body,
                }
            else:
                if status == 429:
                    self._increment("rate_limits")
                    self._cooldown(3.0 * (attempt + 1))
                elif status in {403, 430}:
                    self._cooldown(2.5 * (attempt + 1))
                last = {
                    "ok": False,
                    "technical": status not in {404, 410},
                    "status": status,
                    "url": raw.get("url", target),
                    "error": raw.get("error") or (f"HTTP {status}" if status else "request failed"),
                    "text": body,
                }
                if status in {404, 410}:
                    return last
            if attempt < self.retries:
                time.sleep((0.35 * (2**attempt)) + random.uniform(0.0, 0.2))
        return last or {
            "ok": False,
            "technical": True,
            "status": None,
            "url": target,
            "error": "request failed",
            "text": "",
        }

    def request_json(
        self, route: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        result = self.request(route, params)
        if not result.get("ok"):
            return result
        try:
            result["data"] = json.loads(result["text"])
            return result
        except json.JSONDecodeError:
            result.update(
                {
                    "ok": False,
                    "technical": True,
                    "error": "official endpoint returned non-JSON content",
                }
            )
            return result

    def search(self, query: str) -> dict[str, Any]:
        result = self.request_json(
            "search/suggest.json",
            {
                "q": query,
                "resources[type]": "product",
                "resources[limit]": "10",
            },
        )
        if not result.get("ok"):
            return result
        data = result.get("data", {})
        products = (
            data.get("resources", {}).get("results", {}).get("products", [])
            if isinstance(data, dict)
            else []
        )
        result["products"] = products if isinstance(products, list) else []
        return result

    def catalog_page(self, page: int, limit: int = 250) -> dict[str, Any]:
        result = self.request_json(
            "products.json", {"limit": str(limit), "page": str(page)}
        )
        if not result.get("ok"):
            return result
        data = result.get("data", {})
        products = data.get("products", []) if isinstance(data, dict) else []
        result["products"] = products if isinstance(products, list) else []
        result["page"] = page
        return result

    def product(self, handle: str) -> dict[str, Any]:
        result = self.request_json(f"products/{handle}.js")
        if result.get("ok") and valid_product(result.get("data")):
            return {
                **result,
                "product": result["data"],
                "method": "product-js",
            }
        js_failure = result
        page = self.request(f"products/{handle}")
        if page.get("ok"):
            product = parse_product_html(page.get("text", ""), handle)
            if valid_product(product):
                return {
                    **page,
                    "product": product,
                    "method": "product-page-embedded-json",
                }
        if js_failure.get("status") in {404, 410} and page.get("status") in {404, 410}:
            return {
                "ok": False,
                "technical": False,
                "status": 404,
                "url": page.get("url") or js_failure.get("url"),
                "error": "product JSON and page not found",
            }
        return {
            "ok": False,
            "technical": True,
            "status": page.get("status") or js_failure.get("status"),
            "url": page.get("url") or js_failure.get("url"),
            "error": page.get("error") or js_failure.get("error") or "product data unavailable",
        }


def valid_product(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    variants = value.get("variants")
    return bool(value.get("title")) and isinstance(variants, list) and bool(variants)


def parse_product_html(text: str, handle: str) -> dict[str, Any] | None:
    marker = "window.trackbeeProduct = "
    position = text.find(marker)
    if position >= 0:
        start = position + len(marker)
        try:
            value, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    scripts = re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    for raw in scripts:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict) or value.get("@type") != "ProductGroup":
            continue
        variants = []
        for item in value.get("hasVariant", []):
            if not isinstance(item, dict):
                continue
            identifier = re.search(r"variant=(\d+)", str(item.get("@id", "")))
            title = str(item.get("name", "")).rsplit(" - ", 1)[-1]
            availability = str(item.get("offers", {}).get("availability", ""))
            variants.append(
                {
                    "id": int(identifier.group(1)) if identifier else None,
                    "title": title,
                    "options": [part.strip() for part in title.split(" / ")],
                    "available": availability.endswith("/InStock"),
                }
            )
        return {
            "title": value.get("name"),
            "handle": handle,
            "available": any(item["available"] for item in variants),
            "variants": variants,
        }
    return None


def canonical_candidate(candidate: dict[str, Any]) -> dict[str, Any] | None:
    title = str(candidate.get("title", "")).strip()
    handle = str(candidate.get("handle", "")).strip()
    if not title or not handle:
        return None
    image = candidate.get("image")
    if not image and isinstance(candidate.get("featured_image"), dict):
        image = candidate["featured_image"].get("url")
    return {"title": title, "handle": handle, "image": image}


def catalog_candidate(product: dict[str, Any]) -> dict[str, Any] | None:
    images = product.get("images", [])
    image = None
    if isinstance(images, list) and images:
        first = images[0]
        image = first.get("src") if isinstance(first, dict) else first
    return canonical_candidate(
        {
            "title": product.get("title"),
            "handle": product.get("handle"),
            "image": image,
        }
    )


def fetch_catalog(
    client: ShopifyClient,
    workers: int,
    page_size: int = 250,
    max_pages: int = 100,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    products: list[dict[str, Any]] = []
    fetched: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    page = 1
    # Shopify catalog payloads are large and consume a shared storefront
    # complexity budget. Sequential pages are faster overall than triggering
    # a store-wide cooldown with a short parallel burst.
    batch_size = 1
    while page <= max_pages:
        pages = list(range(page, min(page + batch_size, max_pages + 1)))
        results = parallel_map(
            pages, lambda number: client.catalog_page(number, page_size), batch_size
        )
        stop = False
        for number in pages:
            result = results[number]
            if not result.get("ok"):
                errors.append(f"catalog page {number}: {result.get('error')}")
                return products, fetched, errors
            page_products = result.get("products", [])
            for product in page_products:
                if not valid_product(product):
                    continue
                handle = str(product.get("handle", "")).strip()
                if not handle:
                    continue
                products.append(product)
                fetched[handle] = {
                    "ok": True,
                    "technical": False,
                    "status": 200,
                    "url": client.url(f"products/{handle}"),
                    "product": product,
                    "method": "products-json-catalog",
                }
            if len(page_products) < page_size:
                stop = True
                break
        if stop:
            break
        page += batch_size
    return products, fetched, errors


def candidate_score(product_name: str, candidate_title: str) -> float:
    source = normalize_title(product_name)
    target = normalize_title(candidate_title)
    if source == target:
        return 1.0
    if source.startswith(target) and len(source) - len(target) <= 12:
        return 0.96
    source_words = title_words(product_name)
    target_words = title_words(candidate_title)
    if not source_words or not target_words or source_words[0] != target_words[0]:
        return 0.0
    return SequenceMatcher(None, source, target).ratio()


def select_candidates(
    product_name: str, raw_candidates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    candidates = [canonical_candidate(item) for item in raw_candidates]
    candidates = [item for item in candidates if item]
    exact = [
        item
        for item in candidates
        if normalize_title(item["title"]) == normalize_title(product_name)
    ]
    if exact:
        return exact
    ranked = sorted(
        ((candidate_score(product_name, item["title"]), item) for item in candidates),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not ranked or ranked[0][0] < 0.84:
        return []
    best = ranked[0][0]
    return [item for score, item in ranked if best - score < 0.025]


def source_original_filenames(product: dict[str, Any]) -> list[str]:
    manifest = Path(product.get("source_path", "")) / "product-views.json"
    if not manifest.is_file():
        return []
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [
        str(view.get("original_filename", ""))
        for view in document.get("views", [])
        if isinstance(view, dict) and view.get("original_filename")
    ]


def image_identity_score(candidate: dict[str, Any], originals: list[str]) -> int:
    image = str(candidate.get("image") or "")
    if not image:
        return 0
    image_stem = normalize_title(Path(urlparse(image).path).stem)
    score = 0
    for original in originals:
        original_stem = normalize_title(Path(original).stem)
        if not image_stem or not original_stem:
            continue
        if image_stem == original_stem:
            score = max(score, 3)
        elif image_stem in original_stem or original_stem in image_stem:
            score = max(score, 2)
        elif SequenceMatcher(None, image_stem, original_stem).ratio() >= 0.82:
            score = max(score, 1)
    return score


def normalize_variants(product: dict[str, Any]) -> list[dict[str, Any]]:
    variants = []
    for variant in product.get("variants", []):
        if not isinstance(variant, dict) or not isinstance(variant.get("available"), bool):
            continue
        options = variant.get("options")
        if not isinstance(options, list):
            options = [
                variant[key]
                for key in ("option1", "option2", "option3")
                if variant.get(key) not in (None, "")
            ]
        variants.append(
            {
                "id": variant.get("id"),
                "title": variant.get("title") or " / ".join(str(item) for item in options),
                "options": options,
                "available": variant["available"],
            }
        )
    return variants


def variant_signature(product_result: dict[str, Any]) -> tuple[tuple[str, bool], ...]:
    product = product_result.get("product", {})
    return tuple(
        sorted(
            (str(item.get("title", "")), bool(item.get("available")))
            for item in normalize_variants(product)
        )
    )


def choose_candidate(
    source_product: dict[str, Any],
    candidates: list[dict[str, Any]],
    fetched: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[str]]:
    usable = [item for item in candidates if fetched.get(item["handle"], {}).get("ok")]
    if len(usable) == 1:
        return usable[0], []
    if not usable:
        return None, []
    originals = source_original_filenames(source_product)
    scored = [(image_identity_score(item, originals), item) for item in usable]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], ["duplicate title resolved from source image filename"]
    signatures = {variant_signature(fetched[item["handle"]]) for item in usable}
    if len(signatures) == 1:
        return usable[0], ["multiple exact official pages had equivalent variant availability"]
    return None, ["multiple exact official pages have conflicting variant availability"]


def load_inventory(args: argparse.Namespace) -> dict[str, Any]:
    if args.inventory:
        try:
            document = json.loads(Path(args.inventory).expanduser().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuditError(f"Cannot read inventory: {exc}") from exc
    else:
        source = Path(args.source_products).expanduser().resolve()
        if not source.is_dir():
            raise AuditError(f"Source Products folder not found: {source}")
        document = INVENTORY.inventory(source)
    if not isinstance(document.get("products"), list):
        raise AuditError("Inventory requires a products list")
    return document


def cache_path_for(client: ShopifyClient) -> Path:
    safe_host = re.sub(r"[^a-z0-9.-]+", "-", client.host)
    return Path.home() / ".codex" / "cache" / "pisr-stock-checker" / f"{safe_host}-handles.json"


def load_cache(path: Path, store_url: str) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": "pisr.stock-handle-cache.v1", "store_url": store_url, "entries": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "pisr.stock-handle-cache.v1", "store_url": store_url, "entries": {}}
    if value.get("store_url") != store_url or not isinstance(value.get("entries"), dict):
        return {"schema_version": "pisr.stock-handle-cache.v1", "store_url": store_url, "entries": {}}
    return value


def audit(
    inventory: dict[str, Any],
    client: ShopifyClient,
    workers: int,
    cache: dict[str, Any],
    catalog_threshold: int = 20,
) -> tuple[dict[str, Any], dict[str, Any]]:
    products = inventory["products"]
    entries = cache.setdefault("entries", {})
    candidate_map: dict[str, list[dict[str, Any]]] = {}
    resolution_notes: dict[str, list[str]] = {}
    cached_names = set()
    fetched: dict[str, dict[str, Any]] = {}
    mode = "per-product"
    catalog_errors: list[str] = []
    if len(products) >= catalog_threshold:
        mode = "catalog"
        catalog, fetched, catalog_errors = fetch_catalog(client, workers)
        if catalog_errors:
            evidence = {
                "schema_version": "pisr.stock-evidence.v1",
                "store_url": client.base_url,
                "products": [
                    {
                        "product_name": product["product_name"],
                        "resolution": "unconfirmed",
                        "checked_url": None,
                        "reason": "; ".join(catalog_errors),
                        "notes": [
                            "large-batch catalog fast path stopped before per-product fallback to avoid amplifying a storefront rate limit"
                        ],
                    }
                    for product in products
                ],
                "audit_meta": {
                    "mode": "catalog-blocked",
                    "workers": workers,
                    "request_interval_seconds": getattr(client, "request_interval", None),
                    "transport": getattr(client, "transport", None),
                    "cache_hits": 0,
                    "catalog_product_count": len(fetched),
                    "catalog_errors": catalog_errors,
                    "request_stats": dict(getattr(client, "stats", {})),
                },
            }
            cache["store_url"] = client.base_url
            cache["schema_version"] = "pisr.stock-handle-cache.v1"
            return evidence, cache
        raw_candidates = [item for item in (catalog_candidate(p) for p in catalog) if item]
        for product in products:
            name = product["product_name"]
            selected = select_candidates(name, raw_candidates)
            if selected:
                candidate_map[name] = selected
    else:
        for product in products:
            name = product["product_name"]
            entry = entries.get(name)
            if isinstance(entry, dict) and entry.get("handle"):
                candidate_map[name] = [
                    {
                        "title": entry.get("current_title") or name,
                        "handle": entry["handle"],
                        "image": None,
                    }
                ]
                cached_names.add(name)

    search_names = [
        p["product_name"] for p in products if p["product_name"] not in candidate_map
    ]
    exact_search = parallel_map(search_names, client.search, workers)
    unresolved_search: list[str] = []
    for name in search_names:
        result = exact_search[name]
        if result.get("ok"):
            selected = select_candidates(name, result.get("products", []))
            if selected:
                candidate_map[name] = selected
            else:
                unresolved_search.append(name)
        else:
            resolution_notes[name] = [f"exact store search failed: {result.get('error')}"]

    distinctive_search = parallel_map(
        unresolved_search, lambda name: client.search(distinctive_query(name)), workers
    )
    for name in unresolved_search:
        result = distinctive_search[name]
        if result.get("ok"):
            selected = select_candidates(name, result.get("products", []))
            if selected:
                candidate_map[name] = selected

    guessed_handles = {
        name: shopify_slug(name)
        for name in unresolved_search
        if name not in candidate_map
    }
    all_handles = {
        item["handle"]
        for candidates in candidate_map.values()
        for item in candidates
    } | set(guessed_handles.values())
    handles_to_fetch = all_handles - set(fetched)
    fetched.update(parallel_map(handles_to_fetch, client.product, workers))

    # A stale cache must fall back to live store search before becoming Unconfirmed.
    stale_cached = [
        name
        for name in cached_names
        if not any(fetched.get(item["handle"], {}).get("ok") for item in candidate_map[name])
    ]
    refresh_search = parallel_map(stale_cached, client.search, workers)
    refresh_handles: set[str] = set()
    for name in stale_cached:
        result = refresh_search[name]
        selected = select_candidates(name, result.get("products", [])) if result.get("ok") else []
        if selected:
            candidate_map[name] = selected
            refresh_handles.update(item["handle"] for item in selected)
        entries.pop(name, None)
    if refresh_handles:
        fetched.update(parallel_map(refresh_handles, client.product, workers))

    evidence_products: list[dict[str, Any]] = []
    for product in products:
        name = product["product_name"]
        candidates = candidate_map.get(name, [])
        if candidates:
            selected, notes = choose_candidate(product, candidates, fetched)
            if selected:
                product_result = fetched[selected["handle"]]
                official = product_result["product"]
                variants = normalize_variants(official)
                if not variants:
                    evidence_products.append(
                        {
                            "product_name": name,
                            "resolution": "unconfirmed",
                            "checked_url": client.url(f"products/{selected['handle']}"),
                            "current_title": official.get("title"),
                            "reason": "official product returned no boolean variant availability",
                            "notes": notes,
                        }
                    )
                    continue
                checked_url = client.url(f"products/{selected['handle']}")
                evidence_products.append(
                    {
                        "product_name": name,
                        "resolution": "found",
                        "checked_url": checked_url,
                        "current_title": official.get("title"),
                        "variants": variants,
                        "notes": [f"resolution_method={product_result.get('method')}", *notes],
                    }
                )
                entries[name] = {
                    "handle": selected["handle"],
                    "current_title": official.get("title"),
                    "checked_url": checked_url,
                }
                continue
            errors = [
                fetched.get(item["handle"], {}).get("error")
                for item in candidates
                if fetched.get(item["handle"], {}).get("error")
            ]
            evidence_products.append(
                {
                    "product_name": name,
                    "resolution": "unconfirmed",
                    "checked_url": None,
                    "reason": "; ".join(notes + errors) or "candidate product data could not be verified",
                    "notes": resolution_notes.get(name, []),
                }
            )
            continue

        guessed = guessed_handles.get(name, shopify_slug(name))
        direct = fetched.get(guessed, {})
        exact_result = exact_search.get(name, {})
        distinctive_result = distinctive_search.get(name, {})
        if (
            exact_result.get("ok")
            and distinctive_result.get("ok")
            and direct.get("status") in {404, 410}
            and not direct.get("technical")
        ):
            evidence_products.append(
                {
                    "product_name": name,
                    "resolution": "not_found",
                    "checked_url": None,
                    "not_found_checks": [
                        {"method": "exact_store_search", "result": "not_found", "official": True},
                        {"method": "distinctive_store_search", "result": "not_found", "official": True},
                        {"method": "direct_product_json_page", "result": "not_found", "official": True},
                    ],
                    "notes": [],
                }
            )
        else:
            errors = resolution_notes.get(name, [])
            if direct.get("error"):
                errors.append(f"direct product check failed: {direct['error']}")
            evidence_products.append(
                {
                    "product_name": name,
                    "resolution": "unconfirmed",
                    "checked_url": None,
                    "reason": "; ".join(errors) or "product identity could not be verified",
                    "notes": [],
                }
            )

    evidence = {
        "schema_version": "pisr.stock-evidence.v1",
        "store_url": client.base_url,
        "products": evidence_products,
        "audit_meta": {
            "mode": mode,
            "workers": workers,
            "request_interval_seconds": getattr(client, "request_interval", None),
            "transport": getattr(client, "transport", None),
            "cache_hits": len(cached_names),
            "catalog_product_count": len(fetched) if mode == "catalog" else 0,
            "catalog_errors": catalog_errors,
            "request_stats": dict(getattr(client, "stats", {})),
        },
    }
    cache["store_url"] = client.base_url
    cache["schema_version"] = "pisr.stock-handle-cache.v1"
    return evidence, cache


def concise_summary(
    classification: dict[str, Any], evidence_path: Path, classification_path: Path
) -> dict[str, Any]:
    return {
        "store_url": classification.get("store_url"),
        "product_count": classification.get("product_count"),
        "counts": classification.get("counts"),
        "out_of_stock": classification.get("out_of_stock"),
        "delisted": classification.get("delisted"),
        "unconfirmed": classification.get("unconfirmed"),
        "audit_meta": classification.get("audit_meta"),
        "evidence_output": str(evidence_path),
        "classification_output": str(classification_path),
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Run a concurrent Shopify stock audit")
    source = result.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-products")
    source.add_argument("--inventory")
    result.add_argument("--store-url", required=True)
    result.add_argument("--evidence-output", required=True)
    result.add_argument("--classification-output", required=True)
    result.add_argument("--cache")
    result.add_argument("--no-cache", action="store_true")
    result.add_argument("--workers", type=int, default=6)
    result.add_argument("--timeout", type=float, default=15.0)
    result.add_argument("--retries", type=int, default=3)
    result.add_argument("--request-interval", type=float, default=0.2)
    result.add_argument("--catalog-threshold", type=int, default=20)
    result.add_argument("--transport", choices=("auto", "curl", "urllib"), default="auto")
    result.add_argument("--print-json", action="store_true")
    return result


def main() -> None:
    args = parser().parse_args()
    try:
        inventory = load_inventory(args)
        source_root = Path(inventory.get("source_products", "")).expanduser().resolve()
        evidence_path = Path(args.evidence_output).expanduser().resolve()
        classification_path = Path(args.classification_output).expanduser().resolve()
        if source_root.is_dir():
            for output in (evidence_path, classification_path):
                if is_inside(output, source_root):
                    raise AuditError("Refusing to write audit output inside Source Products")
        if not 1 <= args.workers <= 16:
            raise AuditError("--workers must be between 1 and 16")
        if not 0.0 <= args.request_interval <= 5.0:
            raise AuditError("--request-interval must be between 0 and 5 seconds")
        if args.catalog_threshold < 1:
            raise AuditError("--catalog-threshold must be positive")
        client = ShopifyClient(
            args.store_url,
            timeout=args.timeout,
            retries=args.retries,
            request_interval=args.request_interval,
            transport=args.transport,
        )
        cache_path = Path(args.cache).expanduser().resolve() if args.cache else cache_path_for(client)
        if source_root.is_dir() and is_inside(cache_path, source_root):
            raise AuditError("Refusing to write handle cache inside Source Products")
        cache = (
            {"schema_version": "pisr.stock-handle-cache.v1", "store_url": client.base_url, "entries": {}}
            if args.no_cache
            else load_cache(cache_path, client.base_url)
        )
        evidence, updated_cache = audit(
            inventory,
            client,
            args.workers,
            cache,
            catalog_threshold=args.catalog_threshold,
        )
        classification = CLASSIFIER.classify(evidence)
        classification["audit_meta"] = evidence.get("audit_meta", {})
        atomic_write_json(evidence_path, evidence)
        atomic_write_json(classification_path, classification)
        if not args.no_cache:
            atomic_write_json(cache_path, updated_cache)
        summary = concise_summary(classification, evidence_path, classification_path)
        if args.print_json:
            print(json.dumps(classification, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (AuditError, OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Error: {exc}") from exc


if __name__ == "__main__":
    main()
