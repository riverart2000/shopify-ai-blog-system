# Replace suppliers that have sold out

Status: waiting for approval. Part 1 of 2; Find Products (Social → Find Products) gets its own design.

## Why
Orders have come in for products the supplier had none of. The daily check looks for another supplier when a listing is
gone or its options no longer match, but not when it has simply sold out. On 2026-12-30 that was 6 live products with
every option sold out and 42 with some options sold out.

## What it does
1. After the daily stock check, take the products with an option at 0 at the supplier in this check **and** the one
   before, so a one-day gap changes nothing. Fully sold-out products go first.
2. Look for other suppliers with the search already used for dead listings (`_suppliers_fix`), for every country the
   product is sold in.
3. Move the product automatically (`_move_if_same`) under today's rules: same product by photo, every option matched,
   similar cost, fast delivery. One new rule: the new supplier has at least 10 of **every** option.
4. No clear match: offer the suppliers found on Social → Products with the existing "Use this supplier" button.
5. Nothing found: leave the product as it is and look again after 14 days.

Sold-out options keep going off sale as they do now. Moves are logged in the activity list like today's.

## DSers requests (500 a day, shared by everything)
Measured 2026-12-30: 244 went on the nightly check and 283 on work outside it (one-off supplier searches, delivery
quotes and manual actions). The check read 205 products singly because the ten-at-a-time reading had no saved links yet;
178 products have them now, so the next check should need about 100 (estimate, to be confirmed from `social_api_calls`).

- Search for at most 10 sold-out products a night, those searched longest ago first. The backlog takes about 5 nights.
- Optional searching stops once 300 requests are logged for the UTC day, leaving 200 for stock checks and the owner.
- One-off scripts use the same client, so they are logged and count towards that limit.

## Approaches
- **Extend the daily check (chosen):** reuses the search, the rules, the button and the log.
- A separate job: its own schedule and state for the same work, and it competes for the same requests.
- Only show sold-out products and let the owner search: no automatic recovery, which is the point.

## Builder's notes
- Settings go in `CatalogSettings`: minimum stock 10, products a night 10, retry days 14, daily request limit 300.
- `social_supplier_stock` needs a "last searched" time. The previous check's numbers are already in `before`.
- `sync_supplier_stock` clears the fix of any product that isn't unlinked, and `_bulk_quantities` skips products with a
  fix. Both must allow for a sold-out product that has suppliers on offer, or the offer vanishes and each one costs a
  full read every night.
- Tests: sold out once (no search), twice (moved), new supplier short of one option (offered, not moved), nightly limit,
  request limit, retry after 14 days, offer still there after the next check.

## Not included
Finding new products, backup suppliers kept in advance, and changing prices after a move.
