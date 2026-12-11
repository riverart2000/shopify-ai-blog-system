# Brands: more than one business on Social Autopilot

Social Autopilot runs any number of brands. Each brand has its own settings, voice, channels, campaigns,
posts and image look. Bio Luxe Lab is a Shopify brand (posts come from the catalogue). RevenueMindProAI is
a brand with no catalogue (posts are brand content: tips, checklists, myths, service spotlights). Joe Bains
(`brands/joebains.json`) is the entertainer brand: one post a day in Joe's own voice (a funny thought, a
"try this", a quiz question, a myth, a lesson from his story, a "Book Joe" service post), each service post
linking to that service's own page.

## A brand is one file

`ai-blog-generator-python-server/brands/<name>.json` holds everything about a brand:

| Part | What it sets |
|---|---|
| `store` | id, name, website host |
| `logo_file` | PNG printed on every image |
| `postiz_group` | the brand's channel group in Postiz, by name. Required, see "Keeping brands apart" |
| `settings` | any Social Autopilot setting: brand colours and fonts, captions, schedule, `voice`, `catalog`, `ai`, `guards` |
| `campaigns` | campaigns to create, matched by name when the file is applied again |

Apply it through the running engine (creates the brand, or updates what differs; `name` is the file name
without `.json`):

```
curl -X POST -H "x-api-key: $SOCIAL_API_KEY" -H 'content-type: application/json' \
  127.0.0.1:4000/api/social-engine/brands/apply -d '{"name": "revenuemind"}'
```

To add a brand: copy `brands/revenuemind.json` or `brands/joebains.json`, change the store, logo, Postiz
group, voice, kinds, topics and campaign, and apply the file. No code changes. `logo_file` may be empty: the
brand's name is then printed where the logo would be.

The brand's Postiz group must exist, but it may still be empty. A brand applied before its channels are
connected is switched on and waits: nothing is written, no AI image is spent and nothing is posted. The
hourly channel sync finds channels as soon as they are connected in (or moved into) the brand's group, and
the campaign plans its first post at its next check, a few hours at most. To start at once: Social
Autopilot, choose the brand, Channels, *Sync channels*, then run the campaign.

## What makes a brand different (all in `settings`)

* `catalog.source`: `shopify` or `none`. With `none` every Shopify job (catalogue sync, photo audit,
  automatic promotions, shop-the-feed page) is skipped and the app hides the product pages.
* `voice`: who the AI writes as. `sector`, `compliance_rules`, `voice_rules`, `image_check`, `image_style`.
  A part left empty keeps the built-in UK wellness and food-supplement text, which is what Bio Luxe Lab uses.
* `voice.content_kinds`: the brand's own kinds of brand-content post. Each has a label, a brief (`guidance`),
  an image template, a tag printed on the image (`eyebrow`), how many on-image points to write (`points`)
  and whether each post is about one of the brand's services (`about_offering`).
* `voice.offerings`: the services, each with the only facts the writer may use about it.
* `brand.decoration` (`botanical`, `dots`, `none`) and `brand.heading_weight`: the look of text cards.
* `guards.health_claim_checks`: the food-supplement claim checks. Off for a brand with no health product,
  where "cure" and "fix" are figures of speech.
* `ai.writer`: `postiz` or `local`, see below.

Brand content campaign (`rule_type: brand_content`): `kinds` in posting order, `topics` rotated one per post,
`link_url` for every post (RevenueMind: the book-a-call page), `ai_background` for a Postiz AI scene behind
the card. Image templates for these: `info_points`, `info_points_dark`, `info_statement`.

## Who writes: Postiz AI or the local model

`ai.writer = "postiz"`: Postiz's own AI agent (the one behind "Generate with AI" in the Postiz composer,
reached through the `ask_postiz` tool of Postiz's MCP server) writes captions, brand content and promotion
lines. It gets the engine's whole brief: brand voice, compliance rules, facts and format. Then exactly as
before: the deterministic guard checks the text, the local model reviews it, a rejected draft is rewritten.
If Postiz does not answer, the local model writes. Reviews and planning are always the local model, so no
post is written and checked by the same model.

The agent can also schedule posts. It is told not to, and a reply in which it used any tool is discarded
with an error that says to check the Postiz calendar. Only the live system calls it.

Postiz AI images: `voice.image_style` plus the post's subject is the prompt. Budgets
(`postiz.ai_image_monthly_budget`, `ai_video_monthly_budget`) are counted per brand, so each brand's budget
is its share of the account's monthly allowance. Keep the sum within the plan (Pro: 300 images, 30 videos).

## Keeping brands apart

* In Postiz every channel belongs to a group (customer). A brand only syncs the channels of its own group.
  `brand-apply` refuses to switch a brand on until that group exists; without the group filter a brand
  would see every other brand's channels. A brand posts to its own group's channels and no others.
* In the app, the **Brand** switch at the top of Social Autopilot chooses which brand every page shows.
  The choice is one setting for the whole app, not per browser tab.
* Everything else that calls the engine (Task Agent, Telegram, scripts) keeps talking to the default store,
  Bio Luxe Lab, unless it passes `store_id`.
* API: `GET /api/social-engine/brands`, `POST /api/social-engine/brands/active {"store_id": "..."}`.
* Postiz sends its "post published" webhook to one address, Bio Luxe Lab's. Other brands' posts get their
  status from the reconcile job, which runs every ten minutes.

## Ready-made posts

Something else can write a post and hand it to a brand to send. The Task Agent does this for affiliate
links, through the Joe Bains brand. The engine sends the text exactly as written: it writes no caption, adds
no tracking to the link, never shortens the link and never rewrites the post. It still does what it owns:
it checks the profile's limits, picks a free time, makes the picture and talks to Postiz.

* `POST /api/social-engine/ready-posts` with `{store_id, channel_id, text, first_comment, image_prompt, day,
  dedupe_key}`. Only `channel_id` and `text` are required. `day` is `YYYY-MM-DD` in the brand's time zone
  (empty = today). The answer is `{ok, post_id, scheduled_at, picture, warnings}`. When that day has no time
  left, or the profile already has its ready-made posts for that day (`posts_per_channel_per_day` below),
  the answer is `{ok: false, reason: "no_time", message}` and nothing is created. Sending the same
  `dedupe_key` again returns the first post and creates nothing, so a retry never posts twice.
* The post is refused when the profile isn't connected and switched on, the text is longer than the profile
  takes, a first comment is sent to a network without comments, or the network needs a picture and there is
  none. `GET /api/social-engine/channels` shows each profile's `max_length`, `supports_comments` and
  `media_required`.
* The time is inside the brand's posting window, on one of its posting days, and keeps the usual gap from
  the profile's other posts. Ready-made posts come on top of the brand's own: the brand's
  `schedule.posts_per_channel_per_day` doesn't limit them and they don't use up the brand's daily posts.
  Their own daily number (`ready_posts.posts_per_channel_per_day`) and the network's own daily limit
  (`schedule.daily_caps`) do apply. A failed ready-made post still counts toward its day's number; a
  cancelled one doesn't.
* A ready-made post goes out on the day it was made for or not at all. If it fails it is sent again only
  at a time on that same day; a late one, or one waiting at a time the network won't take, moves only within
  that day. When the day has no time left the post ends as failed with the reason, and its time in the app
  can only be changed to another time on that day ("Publish now" works on that day only).
* The post shows in the app's lists and calendar and can be cancelled like any other. It can't be
  regenerated, and a failed one is never fixed by rewriting its text. "Ready-made post" isn't offered where
  a post type is chosen (Studio, campaigns).
* `POST /api/social-engine/ask` with `{store_id, question, system}` returns `{answer, model}`: one answer
  from a text model, for ideas and sharper wording.

Settings, in the brand file under `settings.ready_posts`:

| Setting | What it is |
| --- | --- |
| `image_model_id` | The image model for pictures (an id from the Models page). Empty: posts go without a picture. |
| `ask_model_id` | The text model that answers `ask`. Empty: `ask` answers with an error naming this setting. |
| `models_store_id` | Whose Models page those two models are on. Empty: the brand's own. |
| `posts_per_channel_per_day` | How many ready-made posts one profile takes per day (Joe Bains: 1). Required: without it a ready-made post is refused with an error naming this setting. |

A brand that isn't a Shopify store has no Models page of its own, so it borrows another brand's: Joe Bains
uses Bio Luxe Lab's (`"models_store_id": "store_1"`). Only ready-made posts and `ask` may borrow; a brand's
backup image and fallback text models must still be its own.
