---
name: pisr-stock-checker
description: "Check whether products in a PISR Source Products folder are currently purchasable on a user-specified store. Use when the user asks for a stock check, inventory availability audit, sold-out review, variant availability check, or delisting check for Ssequence, PROJECTISR, or another corresponding storefront. Inventory product names read-only, resolve exact official product pages, count unavailable variants, classify products with at least 50% unavailable variants as out of stock, and report products absent from the store separately as delisted."
---

# PISR Stock Checker

Audit current storefront availability for products already present in a PISR
Source Products folder. Remain read-only: do not rename, delete, move, download
into, or write metadata back to the Source Products folder.

This skill is an independent preparation/audit step parallel to
`pisr-source-products-collector` and `pisr-aigc-model-generator`. It does not
collect product imagery and is not part of Imagen generation.

## Input gate

Require:

1. one Source Products folder; and
2. one store URL or unambiguous store domain.

Use a Source Products folder explicitly supplied by the user. If none is
supplied, reuse an unambiguous folder from the active context. If multiple
candidate folders exist, ask which one to check. If the store URL/domain is
missing, ask the user for it before browsing.

Do not require the user to provide a separate product list. Derive it from the
folder with `scripts/inventory_products.py`. Ignore category containers,
`views/`, `_derived/`, hidden folders, and loose files. Remove only a recognized
leading priority marker such as `【高】`, `【中】`, or `【低】` from the search
name; preserve the official product wording otherwise.

## Classification contract

Classify each product into exactly one operational result:

- `available`: fewer than 50% of current variants are unavailable;
- `out_of_stock`: at least 50% of current variants are unavailable;
- `delisted`: no exact active product can be found after the required official
  store checks;
- `unconfirmed`: the page or variant evidence cannot be verified reliably.

The user-facing answer always leads with only the requested **Out of Stock**
and **Delisted** lists. Mention `unconfirmed` products afterward only when a
technical or identity blocker exists; never force them into either requested
list.

### Variant denominator

Count every unique current purchasable variant/SKU on the exact product page,
including unavailable variants. Size-only products use all sizes. Products
with color and size options use every returned color × size SKU. Deduplicate by
variant ID or an exact option tuple.

Treat a variant as unavailable only when the official store data says
`available=false`, `sold out`, or prevents purchase for that exact option. Do
not infer unavailability merely because an option is not visible in a cached
snippet. When a genuine single-variant product exposes only product-level
availability, count it as one variant.

Compute:

```text
unavailable_rate = unavailable_variants / total_variants
out_of_stock = unavailable_variants * 2 >= total_variants
```

Exactly 50% is Out of Stock. A found product with 100% unavailable variants is
Out of Stock, not Delisted. If `total_variants` is zero or availability is
hidden by a login, region gate, or broken response, classify it `unconfirmed`.

### Delisted evidence

Do not label a product Delisted from one failed keyword search. Normalize only
the priority prefix, then check at least two independent official-store paths,
normally:

1. exact-title and brand-plus-distinctive-terms store search; and
2. direct product JSON/page, product sitemap, or relevant collection lookup.

A homepage/collection redirect, 404/unpublished response, and absence from
store search are useful signals. General search-engine caches are discovery
evidence only and cannot prove current availability. A renamed or legacy-handle
page is the same product when brand, design identity, and product evidence
match; record the alias and check its variants rather than marking it Delisted.

Read [stock-resolution.md](references/stock-resolution.md) before checking a
Shopify store, handling redirects, or deciding Delisted.

## Workflow

1. Resolve the Source Products folder and store URL without modifying either.
2. Run the inventory script and verify the product count against the visible
   leaf folders.
3. For Shopify, read [stock-resolution.md](references/stock-resolution.md), then
   use the batch fast path below. Do not manually issue one search and one
   product request at a time.
4. For another storefront, search only the supplied store/domain for each clean
   name, prefer structured official data, and preserve exact Variant evidence.
5. Review only the anomaly queue: zero Variants, conflicting same-title pages,
   uncertain aliases, regional differences, blocked requests, and unresolved
   products. Do not re-open every successfully resolved product page.
6. When no exact product resolves, complete the two-path Delisted verification.
7. Return the two requested lists directly in the conversation. Do not create
   or modify a report file unless the user asks for one.

Do not treat rate limits, bot blocks, timeouts, or parsing failures as Delisted.

## Shopify batch fast path

Use `scripts/shopify_batch_audit.py` for Shopify stores. It inventories or
accepts an existing inventory, resolves products concurrently, fetches live
Variant JSON concurrently, falls back to product-page embedded JSON only after
a structured endpoint fails, runs deterministic classification, and writes
all working state outside Source Products.

The runner selects the lower-request strategy automatically:

- fewer than 20 products: use cached handles when valid, then concurrent
  predictive search plus direct live product JSON;
- 20 or more products: read the current official paginated product catalog,
  one page at a time, match requested titles and aliases locally, and use the
  catalog's live Variant booleans; send per-product requests only for
  unresolved identities. Keep catalog pages sequential because their large
  payloads consume a shared Shopify complexity budget.

The large-batch catalog path normally reduces a 70-product audit from roughly
140 storefront requests to about 15–20 requests.

```bash
python3 scripts/shopify_batch_audit.py \
  --source-products "/path/to/Source Products" \
  --store-url "https://store.example" \
  --evidence-output /tmp/pisr-stock-evidence.json \
  --classification-output /tmp/pisr-stock-result.json \
  --workers 6 \
  --request-interval 0.2
```

Use 6 workers with a 0.2-second global request interval by default. This keeps
network work concurrent without sending a request burst that triggers Shopify
rate limits. Reduce to 4 workers and raise the interval to 0.35 after repeated
rate limits or bot challenges; do not fall back to fully serial processing.
The script applies shared cooldown, retries transient failures with bounded
backoff, and isolates failures so one blocked product does not occupy the whole
batch.

If the catalog itself remains rate-limited after retries, stop that run as
`Unconfirmed` and retry after the storefront cooldown. Do not immediately fan
out into one request per product; that amplifies the block and is slower than a
clean retry.

The script maintains a store-specific handle cache under
`~/.codex/cache/pisr-stock-checker/`. The cache stores only the stable mapping
from Source Product name to current official handle. It never caches inventory:
every audit re-fetches live Variant availability. A stale cached handle is
invalidated and re-resolved through official store search. Use `--no-cache`
only for a clean diagnostic run.

Do not manually pre-crawl the catalog or manually search every product. Let the
runner choose the path from the inventory size. Reserve collections, sitemaps,
second-search work, and page-level HTML for identities still unresolved after
the selected structured-data path. This preserves the Delisted evidence
standard without adding the slow path to every product.

The script writes both normalized evidence and the classifier result. Do not
run `classify_stock.py` again unless manually editing or independently testing
the evidence. Read [result-schema.md](references/result-schema.md) before any
manual evidence changes.

## Response contract

Use this structure:

```text
Out of Stock
- Product Name — 4/8 unavailable (50%) — checked product URL

Delisted
- Product Name — not found through store search + product JSON/sitemap
```

For Out of Stock products, include unavailable/total counts and percentage.
For Delisted products, name the official-store checks used. Include current
title/legacy-handle mappings inline when relevant.

When both lists are empty, say clearly that no Out of Stock or Delisted
products were found. If any products are `unconfirmed`, add a short separate
note with the blocker; do not silently present an incomplete audit as complete.

## Acceptance

- Source Products remains byte-for-byte and structurally unchanged.
- Every product leaf folder is inventoried once with a clean official name.
- Every found product maps to one exact official page or documented alias.
- Variant totals use unique current SKUs and exact boolean purchase evidence.
- The 50% threshold is calculated deterministically and includes equality.
- A found but fully sold-out product is Out of Stock, never Delisted.
- Delisted requires two official-store checks; technical failures remain
  Unconfirmed.
- The final answer contains separate Out of Stock and Delisted lists, or an
  explicit statement that neither condition exists.
