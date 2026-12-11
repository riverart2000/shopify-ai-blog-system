# BioLuxeLab Shopify theme safety and rollback

## Current themes

- Live: whichever theme Shopify shows as published (role `MAIN`). Scripts look it up
  instead of naming an ID; on 4 Dec 2026 it was `Updated copy of BioLuxeLab Modern
  Botanical Pre...`, ID `209606738265`.
- Original: `Heritage`, ID `198474465625`, unpublished and kept as the fallback.

## Live snapshots

`live-snapshots/<date>-before/` and `<date>-after/` hold the live theme files (and the
main menu) as they were before and after each scripted change in `scripts/storefront/`.
To undo a change, upload the `-before` files to the live theme again.

## Theme copies awaiting approval

- `Hide Ships From 2026-12-11 (copy of live)`, ID `213672329561`: the live theme of 11 Dec
  plus `scripts/storefront/2026-12-11-hide-ships-from/`. It hides the "Ships From" option
  on the product page, quick add, sticky buy bar and cart for products with one value for
  it; the option name is the theme setting Variant pickers → "Option hidden from shoppers".
  Products with several values keep the selector and are listed in that folder's
  `needs-review.md`. To go live, publish the copy, or run the script with
  `--apply --theme <live id>` if the live theme has changed since.

## Rollback options

1. If the preview is not wanted, keep `Heritage` published and delete or ignore
   the unpublished preview theme.
2. If the redesign is published later, republish `Heritage` from Shopify Admin
   to restore the original store immediately.
3. For a file-level reset, the original downloaded Heritage source is preserved
   in Git commit `ce6cc8f`.

## Preview links

- Store preview: <https://xfxs8g-hn.myshopify.com?preview_theme_id=203311743321>
- Theme editor: <https://xfxs8g-hn.myshopify.com/admin/themes/203311743321/editor>
