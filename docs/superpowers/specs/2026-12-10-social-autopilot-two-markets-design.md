# Social Autopilot with two markets (UK and US)

Date: 10 December 2026. Status: written for approval.

## Why

Since about 8 December the Shopify store has two markets, the UK and the US. Each product
now ships from a warehouse in the buyer's own country, so it arrives faster. As a result,
some products are sold in only one country:

| Sold in | Active products |
|---|---|
| US only | 103 |
| UK and US | 68 |
| UK only | 24 |
| Neither | 6 |

Social Autopilot doesn't know about this. It treats every product published to the online
store as sellable to everyone, and writes every everyday post for the UK: UK hours (08:00–21:00
London), £ prices and British spelling. The social accounts aren't tied to a country, so
every post is seen in both countries. What happens today:

- A UK visitor who clicks a US-only product gets "page not found". A US visitor who clicks a
  UK-only product is redirected to the homepage by Shopify.
- US-only products are posted with £ prices and on UK time. Of the 50 everyday posts for
  US-only products in the last 3 weeks, 31 had a £ price in the caption.
- Promotions already have a UK / US / both setting, but they can feature a product that isn't
  sold in the promotion's country. Two queued "both" promotion posts feature UK-only products.
- The Monday ad shortlist can suggest a US-only product without saying so. An ad aimed at the
  UK would then send people to a dead page.

Most social visitors are American. Over the last 90 days, social sent 286 visits from the US
and 35 from the UK, mostly through Facebook. 171 of the US Facebook visits carry no tracking
tag, so paid ad clicks can't be separated from free posts. Both orders since September came
from the UK.

What success looks like: every post speaks to the people who can buy the product, says who
it's for, and no click from a post lands on a dead page.

## Goals

1. Social Autopilot knows which countries each product is sold in, kept in step with Shopify.
2. Everyday posts follow their product's country: posting hours, currency and spelling.
3. Every product post says who can buy it, in one short line.
4. Promotions only feature products sold in their country.
5. The Monday ad shortlist shows each product's country.
6. A visitor who reaches a product that isn't sold in their country sees what is, instead of
   "page not found". This also rescues old posts, pins and ads that link to products which
   are now US-only.

## Non-goals

- Separate UK and US social accounts or channels. The user has one set of accounts for both.
- US delivery times. None are recorded yet (see Constraints). Posts say where a product
  ships, not how fast, until US times exist.
- Linking a product to its counterpart in the other country. Only about 6 items have a UK
  version and a US version, for example the knee wrap and the bathroom scale.
- Changing how many posts go out, or the mix of content types.
- Blog-article pins. Articles aren't limited by market.

## Anti-goals (would count as failure even if it works)

- Restricting a discount code to one country. Codes work for anyone, anywhere (standing
  rule). A promotion's market changes who it speaks to, never who can use the code.
- Dropping US-only products from everyday posts. The US is where most social visitors come
  from.
- Showing a price in the wrong currency, or a price that isn't the one the buyer will pay.
- Promising a delivery time that isn't backed by data.
- Hardcoding anything the store owner might change: market lists, catalog ids, the wording of
  the "who can buy it" line. Settings live in config the code reads (standing rule).

## Constraints

- **Markets come from Shopify.** Each market has one catalog with a publication: "UK market
  catalog" for the United Kingdom and "USA & Canada Catalog" for the United States. A product
  is sold in a market when it is published to that market's catalog publication
  (`Product.publishedOnPublication(publicationId:)`). Discover the markets, their country
  codes and their publications from the Admin API at sync time. Never store ids in code.
- **Market changes don't always bump a product's `updatedAt`.** Market membership may not
  show up in the 15-minute catch-up sync, so the daily full sync must refresh it. A change
  can take up to a day to reach Social Autopilot. That's acceptable.
- **Delivery days are UK figures only.** `custom.delivery_days_min/max` came from UK supplier
  quotes on 4 December, and the store shows them only to UK visitors. Only 41 of the 103
  US-only products have them, and those are the old UK figures (for example 7–13 days).
- **The theme can't see a product that isn't in the visitor's market.** On the 404 page,
  Liquid can read `request.path` but can't look up a product hidden from the visitor's
  catalog.
- **A US visitor on a UK-only product gets a 301 redirect** from Shopify itself, before any
  theme code runs. It lands on the homepage, which is not a dead end, so it stays as it is.
- **Production runs from `.runtime/m5/release`.** Ship with `scripts/m5/deploy-release.py`.
  Theme files are changed through `themeFilesUpsert` on the live (MAIN) theme, with
  before/after snapshots in `themes/live-snapshots/`, the same way
  `scripts/storefront/2026-12-04-goals-delivery/apply.py` does it.

## Approaches considered

**A. Each post follows its product's country (chosen).** Every product stays in the
everyday pool. A post's country comes from its product: US-only means US, UK-only means UK,
sold in both means both. This reuses the existing promotion markets (`markets.py`), which
already set posting hours, currency and spelling. Trade-off: a UK follower can still click a
US-only post. The "who can buy it" line and the new 404 page soften that, and it affects
roughly 1 in 9 social visitors.

**B. Everyday posts only use products sold in both countries.** No dead clicks, but the 103
US-only products would get no everyday posts, and the US is where most social visitors come
from. Rejected.

**C. Give each channel a country.** This gives the cleanest clicks, but it needs separate UK
and US accounts, which the user doesn't have and doesn't want to split a small following
into. Rejected for now. Revisit if US sales take off.

The user agreed to A on 10 December 2026, after saying the accounts are not country-specific.

## The design

### 1. Markets on each product

- The catalog sync records, for each product, the list of country codes of the markets it's
  sold in. For example `["US"]`, `["GB", "US"]`, or `[]` for none. Store it on
  `social_products` in a new column.
- The full sync looks up the markets once per run: markets, then their catalogs, then each
  catalog's publication. It reads each product's membership with `publishedOnPublication` for
  each publication. Products are read in batches the way the sync already reads them.
- **Unknown is not the same as none.** Rows synced before this change have no value (NULL)
  until the next full sync. While a product's markets are unknown it behaves exactly as it
  does today, so a half-migrated database never hides products. Run a full sync straight
  after deploy.
- Products in no market (`[]`) can't be bought by anyone, so no campaign picks them. Add this
  to `eligible_products` (`services/social_engine/catalog/eligibility.py`), next to the
  existing "in stock" and "excluded" checks.

- **Mapping Shopify markets to post markets.** On 10 December the US market covered only
  the United States, despite its catalog being called "USA & Canada Catalog". The UK market
  covered only the United Kingdom. The column stores country codes. A country with no entry
  in `markets.py`'s `MARKETS` table (for example a future EU market) is left out of the
  post's market, and the sync logs a warning so the owner knows to add one. `MARKETS` stays
  where it is: it already drives promotions, and this work adds no new fixed values to it.
- **Access is already there.** On 10 December, read-only scripts using the store's own app
  credentials (the ones the server uses) read the markets, their catalogs and
  `publishedOnPublication`. No re-authorisation is needed.

### 2. Every product post follows its product's country

- A planned post's market is set from its products in the shared helper every product rule
  uses (`make_item` in `campaigns/rules/_common.py`), not in the everyday rule alone. That
  way new-product, price-drop and other trigger posts get it too if they're switched on.
  (On 10 December the only active campaigns that post products were the three everyday
  campaigns and the promotions.) Promotions keep the market they were set to.
- **The post's market is the overlap:** the countries every product in the post is sold in.
  - Overlap is only the US: `US`.
  - Only the UK: `GB`.
  - Both: `both`.
  - Unknown for any product: `GB`, the old behaviour.
  - So a US-only product plus a product sold in both makes a `US` post.
- Multi-product posts (collage, carousel, roundup) only combine products that share at least
  one country. Those image campaigns are paused today, so this is a small guard in the
  product picker.
- Today promotions set one schedule for the whole campaign
  (`rctx.schedule = schedule_for(config.market, …)`). Everyday posts need the market's hours
  for each post, so the post's market has to reach `schedule_item`. Builder's choice how.
- The market goes into the post's `options["market"]`, exactly as promotions do. The post
  pipeline (`pipeline/generate.py`, which calls `apply_market`) already turns that into the
  right currency, prices and spelling. No change needed there.
- **What each market looks like:**
  - `US`: 09:00–21:00 New York time, Shopify's own US dollar prices, American English.
  - `GB`: as today.
  - `both`: 12:00–22:00 UK time, no price. One post is seen in two currencies, and this is
    how "both" promotions already work.
- **The daily slot cap is per channel, not per market.** US and UK posts share each channel's
  4 daily slots, with the usual 2-hour gap. US hours overlap UK evening hours, so the slot
  planner must keep the gap across both. It already works across campaigns, so this should
  hold. Check it in tests.

### 3. A "who can buy it" line on every product post

- After the caption is written, append one fixed line chosen by the post's market. The AI
  writer never writes or changes this line, so it is always accurate:
  - `US`: "🇺🇸 Ships within the US"
  - `GB`: "🇬🇧 Ships within the UK"
  - `both`: "🇬🇧🇺🇸 Ships to the UK & US"
- The wording lives in the social settings next to the other caption settings, not in code.
  The values above go in the config the settings defaults are read from, not as fallbacks in
  code (standing rule).
- A post with no products (for example the daily value posts) gets no line.
- The line says where a product can be delivered, which is true by definition of the market.
  It makes no warehouse or speed claim, because "most" (not all) products ship locally and
  US delivery times aren't recorded.
- The line goes in the caption body, before the hashtags and signature, so it isn't cut off.
  It counts towards each network's caption length limit, measured the same way Postiz
  measures captions.
- Applies to everyday posts and promotions. Blog-article pins don't get it.

### 4. Promotions only feature products sold in their country

- When a promotion picks products (`campaigns/rules/promotion.py`, via `candidate_products`):
  - `GB` promotions only use products sold in the UK.
  - `US` promotions only use products sold in the US.
  - `both` promotions only use products sold in both.
- Products with unknown markets are allowed, as today.
- This covers the automatic occasion promotions too, because they are ordinary promotion
  campaigns.
- Discount codes are not touched (see Anti-goals).

### 5. Country on the Monday ad shortlist

- Each product on the Monday Telegram ad shortlist shows where it is sold: "US only",
  "UK only" or "UK & US".
- The user can then aim the ad at the right country in Meta Ads. The shortlist's data comes
  from `services/social_engine/analytics/store_results.py`, and the message is built in the
  Task Agent's Telegram notify code. The builder should locate the exact function.

### 6. A useful page for wrong-country visitors

- In the live theme's 404 section (`sections/main-404.liquid` in the theme), when
  `request.path` starts with `/products/`, replace "Page not found" with a short message:
  "This product isn't available in {{ localization.country.name }}. Here's what ships to
  you:".
- Below the message, show a grid of products from the store's best sellers or "all" collection.
  Shopify filters collections by the visitor's market automatically, so the grid only shows
  products they can buy. No backend data is needed.
- Other 404s (not `/products/`) stay as they are.
- A product that was deleted outright also gets this message. "Isn't available" is still true
  for it, so that's fine.
- Make the change the same way the 4 December storefront script did: snapshot the files
  before and after, upload with `themeFilesUpsert`, and support a dry run.

### Already-queued posts

Everyday posts are planned one day ahead, so the 4 queued US-only posts and the 2 "both"
promotion posts with UK-only products will have gone out before this ships. Nothing to
migrate.

## Testing

- Sync: the market lookup maps publications to country codes, a product in both gets both
  codes, unknown stays NULL, and `[]` is excluded from eligible products.
- Everyday rule: a US-only product gets market `US` and New York hours, a both-market
  product gets `both`, unknown gets `GB`. The slot cap and 2-hour gap hold when US and UK
  posts share a channel.
- Promotions: a `US` promotion never picks a UK-only product, and a `both` promotion only
  picks both-market products.
- Caption line: the right line for each market, placed before hashtags, counted in the length
  limit.
- 404 page: fetch a US-only product's page with a UK `localization` cookie and see the new
  message and a grid of UK products. Fetch an unknown non-product path and see the old
  "Page not found".
- After deploy, run a full sync and check the counts match Shopify (103 / 68 / 24 / 6 as of
  10 December, or whatever Shopify says on the day).
- Check that the WELCOME10 signature code works at a US checkout. It appears on US posts too.

## Rollout and rollback

1. Deploy the backend with the new column (added with no default value, so old rows are
   NULL = unknown).
2. Run a full catalog sync, then check the counts.
3. Apply the theme change with its snapshot.
4. Watch the next day's planned posts: US-only products should be on US hours with $ prices
   and the "Ships within the US" line.

To roll back:
- Backend: `deploy-release.py --rollback <backup-dir>`. The old code ignores the new column.
- Theme: upload the `-before` snapshot.

## Calls made without the user (check these)

- Products sold in both countries show **no price** in everyday posts, like "both" promotions
  do today. One post is seen in two currencies. Today these posts show £.
- The shipping line names the **country only**, with no warehouse and no delivery time.
- US visitors on UK-only products keep Shopify's redirect to the homepage.
- The `#bioluxelab_uk` closing hashtag and the WELCOME10 signature stay on US posts.
  The hashtag is the brand's handle, and codes work everywhere.
- Products whose markets are unknown behave as today, and products in no market are never
  posted.
- A post with several products uses the countries they all share, and products with nothing
  in common are never put in one post.
- The posting rules for each market (`MARKETS` in `markets.py`) stay in code as they are
  today. Moving them into config would be separate cleanup.

## Left to the builder

- How a post's market reaches the slot planner (`schedule_item`).
- Where the new column and the setting for the line wording go, following existing patterns.
- Batching the `publishedOnPublication` reads.
- Which collection the 404 grid uses, and its layout, using existing theme blocks.
- Finding the shortlist message code in the Task Agent.
