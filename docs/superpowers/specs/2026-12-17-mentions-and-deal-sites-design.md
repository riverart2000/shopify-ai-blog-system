# Mentions engine and deal sites (Task Agent)

Status: Joe approved the design (2026-12-17). Built on branch `mentions-engine`; plan:
`docs/superpowers/plans/2026-12-17-mentions-and-deal-sites.md`. Setup steps (mailbox, sign-ups, coupon code) below.

## Why

Bio Luxe Lab gets about 330 real visits a month (Shopify sessions, 17 Nov–17 Dec 2026): 231 direct or untracked,
44 Google, 40 Facebook, a handful from other search engines. **No visits come from other websites**, and the
SEO Growth backlink list is empty. Search Console (last run 24 Sept 2026) shows 1 click from 1,071 impressions
at an average position of 66, across 478 published blog posts. Social Autopilot and Postiz already cover social
media. What's missing is other sites talking about the shop: that sends visitors directly, and the links help
Google rank the posts and the free Shopping listings.

The local model now has a 192K context (`~/.config/local-ai/model.json`, Qwen4 35B-A3B). The whole catalogue
(~370 products), a target site's full pages and the history of what was already sent all fit in one prompt, so
each pitch can be written for that one site, with the product that fits it best.

## Goals

1. **Deal sites.** The shop's codes are listed on the deal and voucher sites whose rules let a shop submit its
   own codes (see Part 1: after the research, a one-off job, not a system).
2. **Mentions engine.** Every day the agent finds a few places that could feature a product (journalist and
   editor requests, gift guides, "best X" roundups, sites that invite product submissions). It reads each place,
   picks the best product(s) and writes a pitch for that place. **Every email waits for Joe's tap on Telegram**
   before it is sent, from the shop's own address.
3. The mentions engine reports results (pitches, replies, mentions found live, and visits from deal sites and
   pitched sites by referrer and UTM) as a line in the Monday weekly review.

## Non-goals (this round)

- Free products, samples or paid placements. If a journalist asks for a sample, the agent tells Joe and stops.
- Posting on Reddit, Quora, Facebook groups or forums as the brand, and comments anywhere.
- Paid deal/voucher networks (Awin and the like): Joe said not now.
- Marketplaces (planned separately), ads, a press page on the site, a list page in the admin app (Telegram cards
  and the weekly line are the interface for now; a list page can come later if Joe wants one).

## What would make it a failure even if it works

- A pitch sent without Joe's tap, or to someone who said no or asked not to be emailed again.
- A made-up fact: a product, price, code, review count or health claim that isn't in the shop's own data.
- A health claim the UK advertising rules don't allow (e.g. "treats", "cures", "heals").
- A deal posted with a code that isn't live in Shopify, or after it has ended.
- The shop's domain landing on spam lists, or a site banning the shop for breaking its rules.
- Guessed or scraped personal email addresses.

## How it works

The mentions engine is a Task Agent task type, built on what event promotion and affiliate links already do: the worker's
scheduler check, a planning job plus one job per place, the places table with its Done / Skip / Retry and "ask
Joe" flow, saved logins and Joe's Chrome, Brave search and page fetch, and Telegram cards.

### Identity

Both parts act as **Bio Luxe Lab**, not as Joe's personal accounts or the event types:

- Mailbox: info@bioluxelab.com. It is on the same mail server as the agent's current mailbox; its IMAP/SMTP
  token is in `docs/emails.md` (git-ignored, never printed). It needs **its own mailbox slot** that can read and
  send, with its password in the Keychain: the existing `email_account` table holds one account (id 1) that the
  event types use, and the affiliate mailbox can only read, so neither can be reused or overwritten. (Builder
  check, Claude's call.)
- Name on pitches: **Joe Bains, founder, Bio Luxe Lab** (From name and sign-off; Joe's choice).

### Part 1: deal sites

The research below changed this part. No large UK voucher site lets a shop post its own codes for free: they ban
self-promotion or take codes only through a paid affiliate network. The free route is the US coupon sites' public
submit forms (website, code, description, expiry; no account). Those sites mostly reach people who already
search for "Bio Luxe Lab discount code", so they bring few new visitors. Their value is a store page on large
sites and keeping code-hunters from leaving checkout empty-handed. That is worth a one-off job, not a system.

- **One standing 20% code** for coupon sites (Joe chose 20%, the same as the occasion codes), made with the existing discount helper
  (`services/social_engine/discounts.py`: percent off everything, once per customer, no minimum). The helper needs
  an end date, so the code runs 12 months and is renewed then, which needs no code change. Occasion codes last
  about three days, which may be shorter than the sites' review, so they aren't submitted.
- **One Task Agent task** (the existing generic task type, no new code) submits it in Joe's Chrome to
  RetailMeNot, CouponFollow and SimplyCodes, with the shop link carrying
  `utm_source=<site>&utm_medium=deal`. When the standing code changes, the same task is cloned and run again.
- Honey is left out: it applies codes automatically at checkout for shoppers who would have paid full price.
- No UK voucher sites: they need an affiliate network, and Joe decided not to join one for now (revisit when
  sales grow).

**Outcome (2026-12-17).** The code **BIOLUXE20** exists in Shopify: "Coupon sites 20% (Social Autopilot)", 20% off
everything, live until 17 Dec 2027 (renew it then). None of the three sites took it: each submit form only accepts
codes for a store already in its own list, and Bio Luxe Lab isn't in any of them. So nothing was submitted. The code
is kept, ready to offer as a reader discount when a journalist or guide asks for one, and for the coupon sites if
the shop gets listed later (they add stores they see shoppers searching for).

### Part 2: mentions engine

**A daily run** (`find_mentions`, queued by the same scheduler check once a day at a set hour from the settings
file). Code prepares the first prompt before the model starts:

- the catalogue from the Social Engine `GET /products` (every product not excluded, in a compact form: title,
  price, link, type, tags including the `goal-<handle>` tags);
- UK and US outlets are both in scope (the shop sells to both). A pitch quotes prices in that outlet's market:
  pounds from the catalogue, dollars from `services/social_engine/markets.py` (Storefront prices, already used by
  UK/US promotions). The price check compares against the same market. Brave searches run for both countries.
  (Claude's call: the US market is enabled with free delivery.)
- the notebook: every place pitched before, when, what was sent, the outcome, and everyone who said no or asked
  not to be emailed (they are never pitched again; code enforces it, not the prompt);
- what came in overnight from the request services (their email digests in the info@ inbox, or their request
  pages read in Chrome).

The agent then:

1. **Finds opportunities** (sources checked 17 Dec 2026, see "Research" below):
   - **HARO** (free; 3 emailed digests each weekday) and **SourceBottle** (free to receive and answer; UK and
     North America call-outs). Joe signs up to both with info@bioluxelab.com, because HARO's terms
     (§3.4) don't allow bots on accounts. The agent only reads the digests that arrive in the inbox and answers
     by email. HARO allows product pitches only when a request asks for products.
   - **#journorequest on Bluesky**, read through Bluesky's public search (`api.bsky.app` `searchPosts`, no login;
     checked 17 Dec 2026: ~50 posts in 10 days, a few in wellness, e.g. a Stylist piece on lymphatic drainage).
     Read only, never replying on Bluesky. Many posts link to the brief on another site; the agent follows the
     link and answers only by the email the brief gives. Not on X: X's rules ban scripting its website.
   - **Gift guides and "best X" roundups** being put together or updated (Brave search, fresh results only),
     and sites that publicly invite product submissions or PR pitches.
   Who may be emailed (UK PECR, ICO guidance): an organisation's address (a magazine, a publisher, a company);
   or a person who asked for pitches (a journalist request, a published "PR / product submissions" invitation).
   Never a cold pitch to an individual blogger's own address without such an invitation, and never a guessed
   address or one taken from elsewhere.
2. **Reads each place in full** (the request, the existing guide or roundup, the writer's recent pieces) and picks
   the 1–3 products that fit best, or drops the place if none fits.
3. **Writes the pitch**: short, specific to that request or guide, plain text, product name, price, one link per
   product with `utm_source=<site>&utm_medium=mention&utm_campaign=<place id>`, and the facts that place would
   want, all from the shop's data. Ends with one line offering to stop: reply "stop" and we won't write again.
4. **Sends it to Joe on Telegram** as a card: who it goes to and why (with the link to the request or guide),
   the subject and the pitch, and buttons **Send** and **Skip**. Nothing is emailed until Joe taps Send. A card not
   answered in 3 days (setting) is dropped, since requests go stale.

**Code checks every pitch before the card is made** (rejected pitches go back to the model once, then the place is
dropped):

- every product named and every price, percent and code appears in the catalogue or a live promotion;
- it passes the shop's own claim checks, the same ones Social Autopilot captions pass: `claim_issues` in
  `services/social_engine/ai/guard.py` (health and medicinal claims) and the brand's `banned_terms` from Social
  Autopilot's settings. A new read-only Social Engine endpoint (`POST /check-text`) runs them, so there is one
  rule set for the shop, not a second list in the Task Agent;
- the recipient is not on the no-contact list and was not emailed in the last 60 days (setting);
- at most N pitches waiting or sent per day (setting, start at 5).

**Sending.** On Send, code sends the email from info@bioluxelab.com over SMTP and saves a copy to the mailbox's
Sent folder, so Joe sees the thread in the mail app.

If a request service wants answers through a form on its own site rather than by email (to be checked on the
first real digest from HARO and SourceBottle), the agent never logs in there. The card instead holds the text and
the link, Joe pastes it, and taps **Done** or **Skip**, which the notebook records. That keeps HARO's "no bots on
accounts" rule. (Claude's call.)

**Edit by reply.** Joe may reply to a pitch card with new text; that text replaces the pitch (it goes through the
same checks) and the card is shown again with Send and Skip. Today free-text replies go to the Telegram
assistant, so the bot needs to treat a reply to a pitch card as an edit.

**Replies.** The daily run checks the info@ inbox for replies to sent pitches (by Message-ID/References). A reply
goes to Joe on Telegram with a short summary and a suggested answer; Joe answers from the mail app (the agent
doesn't send replies). A "no" or "stop" adds the sender to the no-contact list.

**Follow-up.** One follow-up after 7 days with no reply (setting), also only on Joe's tap. Never more than one.

**Mentions found.** For places that said yes or published a guide we pitched, the run re-reads the page weekly for
up to 6 weeks and records whether bioluxelab.com is mentioned or linked. Found links are also added to SEO
Growth's backlink list (`seo_backlink_prospects`) so that page shows them.

### Results and learning

- The weekly review gets one line: deal posts this week and visits from `utm_medium=deal`; pitches sent, replies,
  mentions live and visits from `utm_medium=mention` plus any referrer that matches a pitched site
  (`services/social_engine/analytics/store_results.py` already counts sessions by UTM).
- The notebook keeps what kind of place and pitch got replies, and the daily run reads it, so the engine leans
  toward what works.

### Settings

`task-agent/config/mentions.json` and `task-agent/config/deals.json`: daily run hour, pitches per day, days a
card waits, days before a follow-up, days between emails to the same place, deal sites list and their rule notes,
request services. No values in code. Claim rules stay in Social Autopilot's settings (above).

The catalogue comes from `GET /products` (paged, up to 200 a page; it leaves out descriptions, so the run reads
`GET /products/{id}` only for the products it shortlists for a place). Products Social Autopilot excludes
(`excluded: true`) are never pitched.

## Setup before the first real send (builder)

1. Save the info@bioluxelab.com mailbox in the Task Agent (Keychain), test IMAP and SMTP.
2. **Check DKIM.** No DKIM record was found on bioluxelab.com under the common selectors (SPF and a DMARC
   `p=none` record exist). Send a test to another mailbox, read its `Authentication-Results` header over IMAP,
   and if DKIM fails, tell Joe what record the mail host needs. No pitch goes out until SPF and DKIM pass.
3. Joe signs up to HARO and SourceBottle with info@bioluxelab.com (HARO's terms don't allow a bot to do it).
4. First run of each part watched end to end.

## Research (17 Dec 2026)

Deal and voucher sites:

- **UK: no large site lets a shop post its own codes for free.** HotUKDeals ("we don't allow self promotion",
  help.hotukdeals.com/help/who-can-post-deals) and LatestDeals ("Brands are not allowed to self-promote") ban it.
  Savoo takes no submitted codes. VoucherCodes, MyVoucherCodes and NetVoucherCodes take codes only from shops on
  an affiliate network such as Awin, which charges fees and commission.
- **US: free public submit forms** at RetailMeNot (retailmenot.com/submit, "publicly available coupon codes"),
  CouponFollow (couponfollow.com/submit-code) and SimplyCodes, formerly Knoji (simplycodes.com/submit, "public
  multi-use promo codes only", tested on a live cart). Slickdeals is paid only, and posting from a normal account
  gets a merchant banned.

Journalist requests:

- HARO: free, emailed digests, product pitches only when asked, no bots on accounts, pitches scored for AI text.
- SourceBottle: free to receive and answer.
- Qwoted: its terms ban AI-written pitches, and the free plan allows 2 pitches a month. Left out.
- Source of Sources: "zero-tolerance policy for AI". Left out.
- X: scripting its website is banned. Left out; Bluesky is used instead.
- ResponseSource (about £625 per category per year) and JournoLink (£59 a month) are paid. Left out.

Because HARO scores pitches for AI-sounding text, pitches are short and plain, and Joe can change the wording
before sending: Joe replies to the card with new text, and that version is sent.

## Approaches considered

1. **A new Task Agent task type on the existing machinery (chosen).** Reuses the scheduler check, Chrome tools,
   inbox check, Telegram cards and the local model, the way affiliate links do. Deal sites need no new code.
2. A separate "outreach" app or a hosted outreach tool (Pitchbox, BuzzStream, Respona). Paid, another login, and
   it can't use the local model, the shop's data or Joe's Telegram approvals.
3. Running both through Social Autopilot. Social Autopilot is built around Postiz channels and posts; email
   outreach and browser posting on deal sites are what the Task Agent already does.

Joe handed over the how; the choice is Claude's.

## Joe's answers (17 Dec 2026)

1. Standing coupon-site code: 20%.
2. Affiliate network for UK voucher sites: not now.
3. Name on pitches: Joe Bains, founder, Bio Luxe Lab.

## Left to the builder

- Table shapes for the notebook, pitches and no-contact list (Task Agent SQLite).
- Prompt wording, page-reading limits, and how request digests are parsed.
