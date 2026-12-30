# Replace suppliers that have sold out: implementation plan

**Goal:** the daily supplier check finds another supplier for products whose supplier has sold out.

**Spec:** `docs/superpowers/specs/2026-12-30-sold-out-supplier-design.md`. Built natively, in one session, tests first.

**Architecture:** one more step at the end of `sync_supplier_stock`, using the search and move code for dead listings.
A fix carries `sold_out: true`, so later checks keep the offer and still read the product in bulk.

## Constraints
- `CatalogSettings`: `sold_out_min_stock` 10, `sold_out_searches` 10, `sold_out_retry_days` 14, `dsers_optional_requests` 300.
- Never move a product on Advanced mapping, or one with several suppliers.
- Running out of requests in this optional step ends the step, not the check: a repeated check would cost about 100.

## Task 1: search, move, offer
Files: `db/social_engine/{schema,supplier_stock,observability}.py`, `services/social_engine/settings.py`,
`services/social_engine/catalog/{suppliers,supplier_links}.py`, `test_social_engine_suppliers.py`.

- [ ] Migration 13: `social_supplier_stock.searched_at INTEGER NOT NULL DEFAULT 0`; `supplier_stock.set_searched(store_id, product_id)`
- [ ] `observability.count_api_calls(service: str, since: int) -> int`
- [ ] `supplier_links.replace_sold_out(api, ctx, product_id, dsers_product_id, sold_in) -> bool`
- [ ] `_move_if_same(..., min_stock: int = 0)`: every linked option has at least that many
- [ ] `suppliers._replace_sold_out(...)`: who is due, in which order, and when to stop
- [ ] Tests: sold out once; twice; one option short; nightly limit and order; request limit; retry after 14 days; offer
      survives the next check and stays in bulk; offer goes when stock returns; current supplier never offered; draft ignored

## Task 2: wording and docs
- [ ] `app.social.products.tsx`: "sold out" instead of "stopped selling this" when `fix.sold_out`
- [ ] `docs/social-engine/supplier-links.md`
- [x] Full server tests, app typecheck and lint, build, commit
- [ ] Deploy, then check the first run in `social_api_calls` and the activity log

## Review focus
- The same supplier still has other options in stock, so DSers offers it back: leave it out.
- The owner picks a supplier for a sold-out product: shop stock is set afterwards, as for a dead listing.
