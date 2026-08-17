# Stock page resolution

Use the supplied storefront as the only source of truth. Search engines may
help discover a handle, but cached index results do not prove that a product is
currently active or purchasable.

## Exact identity

Resolve in this order:

1. exact clean folder title in store search;
2. brand plus the most distinctive product terms;
3. likely product handle and storefront product JSON;
4. relevant brand/category collection;
5. product sitemap when exposed by the store.

Accept a renamed page only when brand and design identity match the folder
product. Record both the folder title and current title. Reject same-brand
substitutes, visually similar products, alternative revisions, and unrelated
colorways sold as separate pages.

## Shopify storefronts

Prefer structured official data:

- `/products/<handle>.js` commonly returns the product and its `variants` with
  boolean `available` fields;
- `/products/<handle>.json` may work on some themes;
- `/search/suggest.json?q=<query>&resources[type]=product` may expose current
  product candidates;
- `/search?q=<query>&type=product`, collections, and product sitemaps provide
  independent store-native resolution paths.

Verify that the canonical product page remains active. A JSON endpoint found
through a stale cache is insufficient unless the official domain currently
serves it.

Count the variants returned for the exact active product. Deduplicate by
variant ID. If variants use both color and size, count each returned color-size
combination once. Do not multiply options manually when the storefront already
returns explicit variant combinations.

## Separate color pages

If each color is a separate product page, check only the exact page represented
by the folder name. If colors are variants on one exact page, count every
current color-size SKU on that page. Do not merge sibling product pages merely
because they share a style name.

## Delisted decision

Require two distinct official not-found methods. Good combinations include:

- exact store search + product JSON/404;
- store search + product sitemap;
- relevant collection + canonical page redirect/404.

Treat redirects to the homepage or a collection as a not-found signal only
after confirming that no exact product page remains. Treat 429, timeout, CAPTCHA,
login wall, region block, malformed response, and parser failure as technical
failures. They produce `unconfirmed`, never `delisted`.

## Regional behavior

Use the market exposed by the supplied URL. Preserve locale or country path
segments while checking. If the store changes variant availability by market,
state which storefront/market was checked. Do not combine variant states from
different regions in one denominator.
