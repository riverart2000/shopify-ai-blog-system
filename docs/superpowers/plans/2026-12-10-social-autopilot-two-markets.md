# Social Autopilot with two markets — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every Social Autopilot post knows which countries its products are sold in, posts for that market (hours, currency, spelling), says where it ships, never puts a wrong-country product in a promotion, and wrong-country clicks land on a useful page.

**Architecture:** The full catalog sync reads Shopify's markets and stores each product's sold-in country codes in a new `social_products.markets_json` column. A shared helper turns a post's products into a post market (`GB` / `US` / `both`) using the existing `MARKETS` table in `markets.py`; `make_item` puts it on every product post, the slot planner uses that market's hours, and the existing generate pipeline (`apply_market`) already turns it into currency and spelling. A per-market ship line is appended to captions. The theme's 404 page gets a product-path variant, shipped by a storefront script.

**Tech Stack:** Python 3 / aiosqlite / pydantic (server), Shopify Admin GraphQL 2025-10, Shopify Liquid (theme), pytest + pytest-asyncio, Task Agent (Python, respx in tests).

**Spec:** `docs/superpowers/specs/2026-12-10-social-autopilot-two-markets-design.md`

## Global Constraints

- No hardcoded settings (standing rule): ship-line wording lives in `CaptionSettings`; its live values are written into the store's saved settings, not as code fallbacks. `MARKETS` in `markets.py` stays in code as it is (spec: separate cleanup).
- Market country codes are ISO alpha-2 as Shopify returns them (`GB`, `US`). Stored per product as a JSON list; `NULL` = unknown, `[]` = in no market.
- Unknown markets (`NULL`) behave exactly as today: market `GB`, never excluded. Products with `[]` are never posted.
- Post market from products = the countries **all** its products share: only US → `US`, only GB → `GB`, both → `both`. Products with no shared country never go in one post.
- Ship lines (settings values): `GB` "🇬🇧 Ships from within the UK", `US` "🇺🇸 Ships from within the US", `both` "🇬🇧🇺🇸 Ships to the UK & US". No delivery speed. Posts with no products get no line.
- Products sold in both → no price in the caption (existing `both` behaviour of `apply_market`).
- Discount codes stay usable everywhere; never add country limits to codes (standing rule).
- Never print secrets; scripts that touch live data run with `.runtime/m5/venv/bin/python` and the production env (CLAUDE.md).
- Server tests: `cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q`. Task Agent tests: `cd task-agent && ../.venv/bin/python -m pytest -q` (check the README if that venv lacks task-agent deps).

## Review Focus

1. **A product's markets change after a post is planned** (moved from both to US only): the planned post keeps its market. Expected: no crash at generate time; the next plan uses the new market. Covered by Task 3's test that market is read from the item, not re-derived.
2. **Shopify markets query fails or returns a third market (e.g. EU) during full sync.** Expected: the sync still finishes, existing `markets_json` values are left alone on failure, and unknown country codes are stored but ignored by the post-market helper (a product sold in GB+US+DE counts as both). Task 1 tests.
3. **Incremental (15-minute) sync and webhooks write products without market data.** Expected: they must not wipe `markets_json` back to NULL. Task 1 test.
4. **A promotion for `both` where only one product is sold in both** and the post needs 3 products (collage/carousel). Expected: fewer products or the slot is skipped, never a mixed post. Task 4 test.
5. **Ship line on a channel with a tight limit (X, Bluesky 300 chars).** Expected: the ship line is kept and the body is trimmed, same as the signature. Task 3 test.

---

## File map

| File | Change |
|---|---|
| `ai-blog-generator-python-server/db/social_engine/schema.py` | Migration 7: `markets_json` column |
| `ai-blog-generator-python-server/db/social_engine/products.py` | decode `markets`; `set_product_markets()` writer; upsert leaves it alone |
| `ai-blog-generator-python-server/services/social_engine/catalog/shopify_api.py` | `fetch_market_publications()`, `product_ids_on_publication()` |
| `ai-blog-generator-python-server/services/social_engine/catalog/sync.py` | full sync stores markets |
| `ai-blog-generator-python-server/services/social_engine/catalog/eligibility.py` | drop `[]` products |
| `ai-blog-generator-python-server/services/social_engine/markets.py` | `post_market_for()` |
| `ai-blog-generator-python-server/services/social_engine/campaigns/base.py` | `PlanItem.market`; `schedule_item` uses the item's market hours |
| `ai-blog-generator-python-server/services/social_engine/campaigns/rules/_common.py` | `make_item` sets market and `options["market"]` |
| `ai-blog-generator-python-server/services/social_engine/campaigns/selection.py` | `pick_products` never mixes disjoint markets |
| `ai-blog-generator-python-server/services/social_engine/campaigns/rules/promotion.py` | candidates filtered by the promotion's market |
| `ai-blog-generator-python-server/services/social_engine/settings.py` | `CaptionSettings.ship_lines` |
| `ai-blog-generator-python-server/services/social_engine/ai/captions.py` | ship line in `assemble` |
| `ai-blog-generator-python-server/services/social_engine/analytics/reports.py` | `sold_in` on ad candidates |
| `task-agent/src/task_agent/telegram/notify.py` | shortlist shows where sold |
| `scripts/storefront/2026-12-10-two-markets/` | 404 page script + ship-line settings script |

---

### Task 1: Markets on each product (catalog sync)

**Files:**
- Modify: `db/social_engine/schema.py` (add `_V7_PRODUCT_MARKETS`, `Migration(7, "product markets", ...)`)
- Modify: `db/social_engine/products.py` (`_PRODUCT_JSON`, new writer)
- Modify: `services/social_engine/catalog/shopify_api.py`
- Modify: `services/social_engine/catalog/sync.py:146-221` (`sync_catalog`, full mode only)
- Modify: `services/social_engine/catalog/eligibility.py:53-68`
- Test: `test_social_engine_catalog.py`

**Interfaces:**
- Produces:
  - Column `social_products.markets_json TEXT` (nullable, no default). Rows decode to `product["markets"]: list[str] | None` (add `"markets": None` to `_PRODUCT_JSON` so `row_to_dict` decodes it; check `loads` keeps `None` for SQL NULL and `[]` for `"[]"`).
  - `async def set_product_markets(store_id: str, markets: dict[str, list[str]]) -> int` in `db/social_engine/products.py`: one `UPDATE ... SET markets_json=?` per product id; returns rows updated. Never called with partial data.
  - `ShopifyCatalogClient.fetch_market_publications(self) -> list[tuple[list[str], str]]`: for each **active** market, `(country_codes, publication_gid)` of its catalog. Query (verified live 10 Dec):
    `markets(first: 20) { nodes { status regions(first: 50) { nodes { ... on MarketRegionCountry { code } } } catalogs(first: 5) { nodes { ... on MarketCatalog { publication { id } } } } } }`. Skip markets without a publication.
  - `ShopifyCatalogClient.product_ids_on_publication(self, publication_gid: str, product_ids: list[str]) -> set[str]`: batches of 100 via `nodes(ids:) { ... on Product { id publishedOnPublication(publicationId: $pub) } }`; returns legacy ids that are published.
- Consumes: nothing new.

- [ ] **Step 1: Write the failing tests** in `test_social_engine_catalog.py` (use the file's existing fake client / `se_db` fixtures):
  - `test_full_sync_stores_markets_per_product`: fake client returns markets `[(["GB"], "pubUK"), (["US"], "pubUS")]`; products 1 on both, 2 on US only, 3 on neither. After `sync_catalog(store, full=True)`: `get_product(…,"1")["markets"] == ["GB","US"]`, `"2"` → `["US"]`, `"3"` → `[]`.
  - `test_incremental_sync_and_upsert_keep_markets`: after the full sync above, an incremental sync and an `upsert_product` of product 2 leave `markets == ["US"]`.
  - `test_markets_query_failure_keeps_old_markets`: second full sync where `fetch_market_publications` raises → sync summary has no error that stops it, product 2 still `["US"]`.
  - `test_product_in_no_market_is_not_eligible`: product with `[]` is missing from `eligible_products`; product with `None` is present.
- [ ] **Step 2: Run them, expect FAIL** — `cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q test_social_engine_catalog.py -k "markets or no_market"` → errors about missing `markets` key / methods.
- [ ] **Step 3: Implement.** Migration 7: `ALTER TABLE social_products ADD COLUMN markets_json TEXT;` (`_write_product` must not mention it, so upserts keep it). In `sync_catalog`, only when `mode == "full"` and after products are stored: call `fetch_market_publications`; for each, `product_ids_on_publication` with all seen ids; build `{pid: sorted(codes of markets it is on)}` (products on none → `[]`); `set_product_markets`. Wrap that block in `try/except Exception` → `logger.warning` + `summary["markets_error"] = str(exc)`, leaving old values. Record `summary["markets"] = {"GB": n, "US": n, …}` counts for the activity log. Eligibility: `if row.get("markets") == []: continue`.
- [ ] **Step 4: Run them, expect PASS**, then the whole server suite: `../.venv/bin/python -m pytest -q` → all pass.
- [ ] **Step 5: Commit** — `git commit -m "Social Autopilot: store which markets each product is sold in"`

### Task 2: Post market from products, never mixed

**Files:**
- Modify: `services/social_engine/markets.py` (new function next to `market_for`)
- Modify: `services/social_engine/campaigns/selection.py:116-143` (`pick_products`)
- Test: `test_social_engine_markets.py`, `test_social_engine_planning.py`

**Interfaces:**
- Produces:
  - `def post_market_for(products: list[dict]) -> str | None` in `markets.py`: intersect `set(p["markets"])` over products whose `markets` is not `None`, keep only keys in `MARKETS` other than `"both"` (`GB`, `US`); none known → `"GB"` (old behaviour); `{"GB","US"}` → `"both"`; one → it; empty intersection with known data → `None` (caller must not build this post). No products → `"GB"`.
  - `pick_products(...)` gains no new parameter: after choosing the first product, it only adds further products whose `post_market_for([first, other])` is not `None`.
- Consumes: `product["markets"]` from Task 1.

- [ ] **Step 1: Failing tests.**
  - `test_post_market_for_products` (markets tests):
    ```python
    p = lambda m: {"markets": m}
    assert post_market_for([p(["US"])]) == "US"
    assert post_market_for([p(["GB"])]) == "GB"
    assert post_market_for([p(["GB", "US"])]) == "both"
    assert post_market_for([p(["GB", "US", "DE"])]) == "both"
    assert post_market_for([p(None)]) == "GB"
    assert post_market_for([p(["US"]), p(["GB", "US"])]) == "US"
    assert post_market_for([p(["US"]), p(None)]) == "US"
    assert post_market_for([p(["US"]), p(["GB"])]) is None
    assert post_market_for([]) == "GB"
    ```
  - `test_pick_products_never_mixes_markets` (planning tests): candidates US-only, GB-only, both; `pick_products(count=3, order="latest", …)` starting from the US-only product returns only US-only and both products.
- [ ] **Step 2: Run, expect FAIL** (`ImportError: post_market_for`).
- [ ] **Step 3: Implement** as specified above.
- [ ] **Step 4: Run, expect PASS**; full server suite passes.
- [ ] **Step 5: Commit** — `"Social Autopilot: a post's market comes from its products"`

### Task 3: Every product post follows its market (hours, currency, ship line)

**Files:**
- Modify: `services/social_engine/campaigns/base.py` (`PlanItem`, `RuleContext.schedule_item`, `schedule_item_with_priority` retry copy)
- Modify: `services/social_engine/campaigns/rules/_common.py:29-56` (`make_item`)
- Modify: `services/social_engine/campaigns/rules/promotion.py` (its `make_item` call keeps passing the promotion's own market)
- Modify: `services/social_engine/settings.py` (`CaptionSettings`)
- Modify: `services/social_engine/ai/captions.py` (`assemble` call at ~L518)
- Test: `test_social_engine_markets.py`, `test_social_engine_ai.py`

**Interfaces:**
- Consumes: `post_market_for` (Task 2); existing `schedule_for(market, schedule)` and `apply_market` in `markets.py`.
- Produces:
  - `PlanItem.market: str = "GB"`. `make_item(..., market: str | None = None)`: `market = market or post_market_for(products)`; sets `item.market` and `options["market"] = market` (only when products exist or market was passed). Every rule that calls `make_item` gets this with no change of its own.
  - `RuleContext.schedule_item` builds its window from `schedule_for(item.market, settings.schedule)` instead of the store schedule when `item.market != "GB"`. Promotions already pass a market-specific schedule; keep their behaviour identical (their tests must still pass unchanged).
  - `CaptionSettings.ship_lines: dict[str, str] = Field(default_factory=dict)`: keys `GB`, `US`, `both`. No default wording in code.
  - In `captions.py`, the line appended for a post = `captions.ship_lines.get(request.texts.get("market") or "")`, only when the post has products. Pass `signature="\n".join(filter(None, [ship_line, signature]))` to `assemble`, so it is kept when trimming and still appears on promotions, which drop the WELCOME10 signature because they carry their own code. `apply_market` must put `market` into `texts` (it already sets `texts["audience"]`; add `texts["market"] = m.key`).

- [ ] **Step 1: Failing tests.**
  - `test_us_only_product_gets_us_market_and_new_york_hours` (markets tests): a `RuleContext` with a test planner (copy the setup of the existing US-hours promotion test at ~L75); `make_item` with one product `markets=["US"]` → `item.market == "US"`, `item.options["market"] == "US"`; after `schedule_item`, every scheduled time in `America/New_York` is within the US window from `MARKETS["US"]`. Through `apply_market` with a fake US price of 16.0 (graphql stub as in the existing US-price test), `settings.brand.currency_symbol == "$"` and the shown product's `price_min == 16.0`.
  - `test_both_market_product_gets_both_hours_and_no_price`: product `["GB","US"]` → `"both"`; through `apply_market`, `settings.captions.include_price is False`.
  - `test_unknown_market_product_behaves_as_before`: `markets=None` → `"GB"`, schedule window equals the store's own.
  - `test_planned_post_keeps_its_market_when_product_changes`: plan with `["GB","US"]`, then set product to `["US"]`; the stored post's `options["market"]` is still `"both"`.
  - `test_ship_line_per_market_and_kept_when_trimmed` (ai tests): settings `ship_lines={"GB": "🇬🇧 Ships from within the UK", "US": "🇺🇸 Ships from within the US", "both": "🇬🇧🇺🇸 Ships to the UK & US"}`; caption for a US post contains "🇺🇸 Ships from within the US" before the hashtags; on a 300-char channel (Bluesky profile) with a 600-char body, the ship line is still present and the caption fits.
  - `test_no_ship_line_without_products`: a brand-content post (no products) has no ship line.
  - `test_promotion_keeps_ship_line_without_signature`: request texts with `coupon_code` set and market `US` → caption has the US ship line and no WELCOME10 signature.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** per Interfaces. Copy `market` in the `schedule_item_with_priority` retry `PlanItem(...)`.
- [ ] **Step 4: Run, expect PASS**; full server suite passes (existing promotion market tests unchanged).
- [ ] **Step 5: Commit** — `"Social Autopilot: product posts follow their market and say where they ship"`

### Task 4: Promotions only feature products sold in their market

**Files:**
- Modify: `services/social_engine/campaigns/rules/promotion.py:149` (after `candidate_products`)
- Test: `test_social_engine_markets.py`

**Interfaces:**
- Consumes: `product["markets"]`.
- Produces: `def sold_in_market(product: dict, market: str) -> bool` in `markets.py`: `None` markets → True; `GB`/`US` → that code in markets; `both` → both codes in markets.

- [ ] **Step 1: Failing tests.**
  - `test_promotion_candidates_match_its_market`: candidates US-only, GB-only, both, unknown. `GB` promotion plans only GB-only, both, unknown; `US` only US-only, both, unknown; `both` only both and unknown.
  - `test_both_promotion_with_one_shared_product_never_mixes`: `both` promotion needing 3 products for a collage with only one shared product → the planned post has 1 product or the slot is skipped; never a US-only product in it.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `candidates = [p for p in candidates if sold_in_market(p, config.market)]` right after `candidate_products`.
- [ ] **Step 4: Run, expect PASS**; full suite passes.
- [ ] **Step 5: Commit** — `"Promotions: only products sold in the promotion's country"`

### Task 5: Ad shortlist shows where each product is sold

**Files:**
- Modify: `ai-blog-generator-python-server/services/social_engine/analytics/reports.py:66-99` (`ad_candidates`)
- Modify: `task-agent/src/task_agent/telegram/notify.py:311-…` (`ad_shortlist`)
- Test: `ai-blog-generator-python-server/test_social_engine_store_results.py`, `task-agent/tests/test_telegram.py`

**Interfaces:**
- Produces: each candidate dict gains `"sold_in": "UK only" | "US only" | "UK & US" | ""` (from the post's product `markets`; `""` when unknown). The Task Agent prints `· Sold in: <value>` after the title when non-empty.

- [ ] **Step 1: Failing tests.** Extend `test_ad_candidates_are_the_most_watched_videos_with_a_paid_link` setup with a US-only product → `candidates[0]["sold_in"] == "US only"`. In `test_telegram.py`, a new `test_ad_shortlist_says_where_each_product_is_sold`: mocked candidate with `"sold_in": "US only"` → the sent message contains `"Sold in: US only"`; a candidate with `""` has no "Sold in".
- [ ] **Step 2: Run both, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run both suites, expect PASS.**
- [ ] **Step 5: Commit** — `"Ad shortlist: say where each product is sold"`

### Task 6: Ship-line settings, wrong-country 404 page, deploy and live check

**Files:**
- Create: `scripts/storefront/2026-12-10-two-markets/plan.json` (store id, API version, ship lines, 404 copy, collection handle for the grid)
- Create: `scripts/storefront/2026-12-10-two-markets/apply.py` (copy the structure of `scripts/storefront/2026-12-07-signup-teachers/apply.py`: dry run by default, `--apply` writes, snapshots `themes/live-snapshots/2026-12-10-*-before/` and `-after/`)
- Create: `scripts/storefront/2026-12-10-two-markets/main-404.liquid`
- Modify (repo copy): `themes/bioluxelab-modern-botanical/sections/main-404.liquid`

**Interfaces:**
- Consumes: `CaptionSettings.ship_lines` (Task 3).
- The script does two things: (1) `save_settings`-style deep merge of `{"captions": {"ship_lines": …}}` into the store's `social_engine.settings` (through the server's settings API or the same DB write `save_settings` does; never by editing code); (2) uploads the 404 section to the live theme with `themeFilesUpsert`.
- 404 section: when `request.path` starts with `/products/`, replace the heading and text with plan.json's copy: "This product isn't available in {{ localization.country.name }}" / "Here's what ships to you", followed by a product grid from the collection handle in plan.json (Shopify filters it by the visitor's market). Other paths render exactly as before.

- [ ] **Step 1: Dry run** — `.runtime/m5/venv/bin/python scripts/storefront/2026-12-10-two-markets/apply.py` → prints the settings patch and the theme diff, writes nothing.
- [ ] **Step 2: Deploy the server and Task Agent** — `cd ai-blog-generator-app && npm run build`, then `.runtime/m5/venv/bin/python scripts/m5/deploy-release.py --plan`, then `--deploy`. Confirm migration 7 ran (`schema_version` = 7).
- [ ] **Step 3: Apply** — `apply.py --apply`; snapshots exist before and after.
- [ ] **Step 4: Live checks** (spec "How we'll know it works"):
  - Run a full catalog sync; counts in the summary match Shopify: about 103 US only, 68 both, 24 UK only, 6 none.
  - `curl -b localization=GB https://bioluxelab.com/products/<US-only handle>` shows "isn't available in" and UK products; `/products/does-not-exist-xyz` too; `/pages/does-not-exist-xyz` shows the old page.
  - Next day's planned posts: US-only products have market `US`, New York hours, $ prices, and the "🇺🇸 Ships from within the US" line.
- [ ] **Step 5: Commit and push** — `"Storefront: wrong-country product page; ship lines on"`; update `docs/social-engine` README section on markets; `graphify update .`.
