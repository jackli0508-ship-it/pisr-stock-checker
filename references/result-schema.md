# Stock evidence and result schema

Write normalized evidence to a temporary JSON file outside Source Products.
The classifier performs threshold math; it does not browse.

## Input

```json
{
  "schema_version": "pisr.stock-evidence.v1",
  "store_url": "https://store.example",
  "products": [
    {
      "product_name": "Brand Product Name",
      "resolution": "found",
      "checked_url": "https://store.example/products/exact-handle",
      "current_title": "Brand Product Name",
      "variants": [
        {
          "id": 1001,
          "title": "Black / S",
          "options": ["Black", "S"],
          "available": true
        },
        {
          "id": 1002,
          "title": "Black / M",
          "options": ["Black", "M"],
          "available": false
        }
      ],
      "notes": []
    },
    {
      "product_name": "Brand Missing Product",
      "resolution": "not_found",
      "checked_url": null,
      "not_found_checks": [
        {"method": "store_search", "result": "not_found", "official": true},
        {"method": "product_sitemap", "result": "not_found", "official": true}
      ],
      "notes": []
    }
  ]
}
```

Allowed `resolution` values are `found`, `not_found`, and `unconfirmed`.
For `found`, provide every unique current variant and a real boolean
`available`. For `not_found`, provide the official methods actually checked.
Use `unconfirmed` plus `reason` when access, identity, or availability remains
uncertain.

Run:

```bash
python3 scripts/classify_stock.py \
  --input /tmp/pisr-stock-evidence.json \
  --output /tmp/pisr-stock-result.json
```

## Output

The output contains `available`, `out_of_stock`, `delisted`, and `unconfirmed`
arrays plus counts. `out_of_stock` entries include total, unavailable count,
rate, and percentage. `delisted` entries include the distinct official
not-found methods. The user-facing response uses only Out of Stock and Delisted
as the primary lists; Available is summarized and Unconfirmed is disclosed only
as an audit caveat.
