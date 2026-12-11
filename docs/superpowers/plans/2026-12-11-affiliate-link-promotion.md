# Affiliate Link Promotion Implementation Plan

> **For agentic workers:** each task below is given to one implementer. Read the spec first, then your task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Task Agent template that takes one of Joe's affiliate links and promotes it on a schedule, on his
personal profiles (through the Social Engine) and on outside sites that welcome referral links (in his Chrome),
keeping a notebook per link.

**Architecture:** The Social Engine gets two small routes: publish ready-made text to one channel of a brand, and
ask the brand's Grok text model. The Task Agent gets a notebook (five tables), a repeat schedule on the worker's
scheduler, a planning task type `promote_link` and a posting task type `promote_link_post` that reuses the event
promotion's place machinery (`promotion_targets`, needs-you flow, Done button). The admin app gets an Affiliate
links page, a tick-box field kind and a mailbox section.

**Tech Stack:** Python 3 (FastAPI, pydantic, pydantic-ai, APScheduler, SQLite), Remix + TypeScript.

**Spec:** `docs/superpowers/specs/2026-12-11-affiliate-link-promotion-design.md` (read all of it, including
"Settled after the builder check").

## Global Constraints

- Work only in `/Users/joebains/shopify-ai-blog-system-affiliate` (branch `affiliate-links`). The other checkout
  runs the live Task Agent: never edit it. Do not commit, stage or push; the lead does that.
- Never read or print `.env` files, `postiz-api-access.txt` or `docs/emails.md`.
- Tests must not publish and must not call a real model, Postiz, Telegram or a mailbox.
- No setting in code: numbers, labels, model ids, provider lists and the brand's id live in
  `task-agent/config/affiliate.json` (Task Agent) or the brand's settings (engine). A missing setting fails with
  a message naming the file, never a built-in fallback. Test fixtures may use example values.
- Reuse what exists; add no dependency. Follow the surrounding code's style, error types and test layout.
- User-facing text is plain English, no jargon. Joe's affiliate links and the mailbox address are never written
  in the repo (tests use `https://example.com/r/abc`).
- Test commands:
  - Task Agent: `cd task-agent && PYTHONPATH=src /Users/joebains/shopify-ai-blog-system/task-agent/.venv/bin/python -m pytest -q`
  - Server: `cd ai-blog-generator-python-server && /Users/joebains/shopify-ai-blog-system/.venv/bin/python -m pytest -q <file>`
  - App: `cd ai-blog-generator-app && npm run typecheck && npm run lint` (`node_modules` is linked in)
- Codebase questions: the knowledge graph is in the other checkout. Run
  `cd /Users/joebains/shopify-ai-blog-system && graphify query "<question>"` before your first grep or file read,
  then read and edit files only in this working copy (same relative paths).

## Review Focus

1. A worker restart or a retried run must never post the same thing twice (Task 3: `test_finish_twice_posts_once`;
   Task 1: `test_same_dedupe_key_returns_same_post`).
2. The Joe Bains brand has no channels today: a link with no profiles still queues and runs, and a plan that
   names a channel is rejected (Task 3: `test_plan_rejects_channel_that_is_not_free`, `test_link_without_profiles`).
3. The engine is down or its key is unset: the run finishes, each post is recorded as dropped with the reason,
   and the link runs again tomorrow (Task 3: `test_engine_down_drops_posts_and_reschedules`).
4. The link must reach the post untouched: query string kept, no UTM, no short link; the same link with or
   without a trailing slash is one row (Task 1: `test_link_is_published_unchanged`; Task 2: `test_same_link_one_row`).
5. The mailbox isn't set up: `check_inbox` says so and the job asks Joe instead of crashing (Task 2:
   `test_check_inbox_without_mailbox`).

---

### Task 1: Social Engine — ready-made posts and "ask"

**Files:**
- Create: `ai-blog-generator-python-server/services/social_engine/pipeline/ready_post.py`
- Create: `ai-blog-generator-python-server/routes/social_engine/ready_posts.py` (add to `ROUTERS` in `routes/social_engine/__init__.py`)
- Modify: `services/social_engine/settings.py` (new block), `services/social_engine/models.py` (label),
  `services/social_engine/pipeline/media_sources.py` (`fallback_image`), `pipeline/publish.py` (short links),
  `pipeline/actions.py` (regenerate refusal), `db/social_engine/posts.py` (`capacity_targets`),
  `routes/social_engine/overview.py` (`_channel_view`), `brands/joebains.json`, `docs/social-engine/brands.md`
- Test: `ai-blog-generator-python-server/test_social_engine_ready_posts.py`

**Interfaces (produced; Tasks 2–4 rely on them):**

- `POST /api/social-engine/ready-posts`, body `{store_id, channel_id, text, first_comment="", image_prompt="",
  day="" (YYYY-MM-DD in the brand's time zone; empty = today), dedupe_key=""}`.
  - Sent: `{"ok": true, "post_id": str, "scheduled_at": int, "picture": bool, "warnings": [str]}`.
  - No time left on that day: `{"ok": false, "reason": "no_time", "message": str}` (HTTP 200, nothing created).
  - Anything else wrong is the engine's usual `ValidationError` / `ConfigurationError` response.
- `POST /api/social-engine/ask`, body `{store_id, question (max 4000 chars), system=""}` → `{"answer": str, "model": str}`.
- `GET /api/social-engine/channels` rows gain `max_length` (the channel's own limit, else the network's),
  `supports_comments` and `media_required`. Existing keys unchanged.
- `GET /api/social-engine/posts/{post_id}` is unchanged and already returns the post's status, its channel
  versions and `metrics`.
- Brand settings block `ready_posts`: `models_store_id` (whose Models page to use; empty = the brand's own),
  `image_model_id`, `ask_model_id`. Empty ids mean "not set".

**Behaviour to build (`create_ready_post(store_id, *, channel_id, text, first_comment, image_prompt, day, dedupe_key) -> dict`):**

- The channel must be connected and enabled for that brand. `text` must fit the channel's limit. A first comment
  is refused on a network whose profile has no comments.
- Time: on `day`, inside the brand's posting window, in the future, keeping the usual gap from every other post
  on that channel and the network's allowance window. Use `SlotPlanner`; do not write a second planner. The
  brand's `posts_per_channel_per_day` does not apply to ready posts, and ready posts do not count against it:
  `capacity_targets(..., include_ready=False)` leaves them out for every existing caller, and this service asks
  with `include_ready=True`.
- Picture: when `image_prompt` is given, make one image with `ready_posts.image_model_id` from the Models page of
  `models_store_id` (extend `fallback_image` with optional `model_id` / `models_store_id` arguments; its current
  callers keep today's behaviour). If no model is set or it fails: go without, add a warning. If the network
  needs media and there is none: `ValidationError`.
- Store one post (`rule_type="ready"`, `content_type="ready_text"`, `publish_mode="schedule"`, status
  `approved`, option `raw_links: true`) with one channel version whose caption is `text` exactly, then enqueue
  `post.publish`. Build the version's settings the way `generate.py` does for that network (reuse
  `_platform_settings` and the channel's defaults). No caption writing, no UTM, no guard rewrite.
- `publish.py` sends `short_links=False` for a post with `raw_links`.
- A repeated `dedupe_key` returns the first post's answer and creates nothing.
- `ready_text` is a module constant with a label in `CONTENT_TYPE_LABELS`. Do not add it to the `ContentType`
  enum if any picker or campaign rule lists the enum's members. "Regenerate" on a ready post answers with a
  `ValidationError` ("This post's text was written outside the engine, so it can't be regenerated.").
- `ask_model`: one completion from `ready_posts.ask_model_id` through `RegistryModelProvider` (see
  `founder/scripts.py::router_for`); unset → `ConfigurationError` naming the brand file setting.
- `brands/joebains.json`: add `"ready_posts": {"models_store_id": "store_1", "image_model_id": "282ef548-fcfa-4487-804c-a24ed21bf3f5", "ask_model_id": "22bf66a3-a7c8-4971-aa54-3cf93ea4029f"}`.
  Check `BrandFile` / settings validation accepts it and that applying the brand file keeps working.

- [ ] **Step 1: Write the failing tests** (follow the fixtures of a neighbouring `test_social_engine_*.py` that
  uses the dry-run publisher):
  - `test_ready_post_is_approved_with_exact_text` (caption == text, first comment stored, publish job queued)
  - `test_link_is_published_unchanged` (text holding `https://example.com/r/abc?x=1&y=2` reaches the publisher
    byte for byte and `short_links` is False even when the brand has short links on)
  - `test_text_over_channel_limit_is_refused`, `test_first_comment_refused_where_unsupported`,
    `test_unknown_or_disabled_channel_is_refused`
  - `test_no_time_left_today` (`ok` False, `reason == "no_time"`, no post row)
  - `test_ready_post_ignores_brand_daily_cap` (cap 1 and a brand post already today: the ready post still gets a
    time today, at least the minimum gap away) and `test_ready_post_leaves_brand_slot_free`
  - `test_same_dedupe_key_returns_same_post`
  - `test_picture_model_unset_goes_without` and `test_media_required_without_picture_is_refused`
  - `test_regenerate_refused_for_ready_post`
  - `test_ask_without_model_is_configuration_error`, `test_ask_returns_answer` (provider stubbed)
  - `test_channels_view_has_limits`
- [ ] **Step 2: Run them, see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the new file, then the whole server suite (`-q`), all green.**
- [ ] **Step 5: Add a short "Ready-made posts" section to `docs/social-engine/brands.md`** (the two routes, the
  `ready_posts` settings, that they borrow another brand's Models page).

### Task 2: Task Agent — settings file, notebook, mailbox, affiliate logins

**Files:**
- Create: `task-agent/config/affiliate.json`, `task-agent/src/task_agent/affiliate.py`
- Modify: `task-agent/src/task_agent/db.py` (tables), `accounts.py` (scope), `event_types.py` (share the mailbox
  reader), `tools/browser.py` (scope, inbox, never-open), `api.py` (mailbox routes), `API.md`
- Test: `task-agent/tests/test_affiliate.py`

**Interfaces (produced):**

`config/affiliate.json` (these keys; values here are the starting values):

```json
{
  "brand_store_id": "joebains",
  "frequencies": {"every day": 1, "every other day": 2, "every week": 7},
  "run_hour": 7,
  "check_seconds": 300,
  "ceiling_per_profile_per_day": 1,
  "max_new_signups_per_run": 1,
  "notebook_chars": 24000,
  "recent_actions": 30,
  "ad_labels": {"default": "#ad"},
  "ad_label_position": "start",
  "excluded_providers": ["reddit"],
  "unticked_providers": ["instagram", "instagram-standalone"],
  "planner": {"max_steps": 60, "max_minutes": 45},
  "poster": {"max_steps": 150, "max_minutes": 60},
  "engine_timeout_seconds": 240
}
```

`task_agent/affiliate.py`:

- `class AffiliateError(ValueError)`; `class AffiliateConfig(BaseModel)` (strict, `extra="forbid"`);
  `load_config(path: Path | None = None) -> AffiliateConfig` (default `ROOT / "config" / "affiliate.json"`).
- `normalize_link(url: str) -> str` (scheme and host lower-cased, trailing slash dropped, query kept).
- `AFFILIATE_SCOPE = "affiliate"` lives in `accounts.py`.
- `class AffiliateStore(store: JobStore, config: AffiliateConfig, tz: ZoneInfo)` with:
  - `upsert_link(link, *, about="", my_experience="", how_often, profiles: list[str], update=True) -> dict`
    (finds by `normalize_link`; `update=False` leaves an existing row's fields alone; a re-queued paused or ended
    link becomes active when `update=True`)
  - `get_link(link_id) -> dict`, `find_link(url) -> dict | None`, `list_links() -> list[dict]` (each with
    `referrals`, `paid_referrals` from the latest result and `posts`, `listings` counts), `link_urls() -> list[str]`
  - `set_status(link_id, status, reason="")`, `set_how_often(link_id, how_often)` (unknown value → `AffiliateError`)
  - `save_brief(link_id, brief: dict, programme: str)`, `save_offer_text(link_id, text: str)`
  - `add_note(link_id, job_id, kind, text) -> int` with kind in `learned | ideas | next | notice`;
    `notes(link_id, kind=None, limit=None) -> list[dict]`; `unsent_notices() -> list[dict]`; `mark_notice_sent(note_id)`
  - `add_action(link_id, job_id, *, kind, channel_id="", place_id=None, angle="", format="", tone="", text="",
    link_in="", scheduled_for: date | None = None, status, note="", post_id="") -> int` (kind `post | listing`;
    status `scheduled | published | failed | dropped | posted | already_listed | skipped | needs_you`);
    `update_action(action_id, **fields)`; `actions(link_id, limit=None) -> list[dict]`;
    `open_post_actions(link_id) -> list[dict]` (posts still `scheduled`); `has_actions(job_id) -> bool`;
    `action_for_child(job_id) -> dict | None`
  - `add_result(link_id, day: date, referrals: int | None, paid_referrals: int | None)`; `results(link_id) -> list[dict]`
  - `upsert_place(url, name, rules) -> dict`; `update_place(place_id, **fields)`; `places() -> list[dict]`
  - `taken(day: date) -> dict[str, int]` (posts per channel on that local day, every link, statuses
    `scheduled | published`); `free_profiles(link: dict, day: date) -> list[str]`
  - `next_run(how_often: str, after: date) -> datetime` (UTC instant of `run_hour` local, that many days on);
    `finish_run(link_id, *, ok: bool, today: date)` (ok → by frequency; not ok → tomorrow; sets `last_run` when ok)
  - `due_links(now: datetime) -> list[dict]` (active, `next_run <= now`, longest since `last_run` first, never-run first)
  - `weekly_summary(since: datetime) -> str` ("" when there are no links): per link what went out, the best post
    by its numbers, sign-ups this week, and anything paused, ended or waiting for Joe.
- `class AffiliateMailbox(store: JobStore)`: `get() -> dict` (`address, imap_host, imap_port, imap_username,
  has_password`), `save(values: dict, password="") -> dict`, `async test() -> None`,
  `async recent(minutes=30, limit=10) -> list[dict]`. Password in the Keychain as `affiliate:imap`; the rest in
  the Task Agent database; no sending details exist. It reuses the IMAP login and read functions in
  `event_types.py` (make them public rather than copying them).

Tables (in `db.py`'s schema, created for old databases too): `affiliate_links` (link unique, programme, about,
my_experience, how_often, profiles JSON, status `active | paused | ended`, status_reason, brief JSON, offer_text,
last_run, next_run, timestamps), `affiliate_notes`, `affiliate_actions`, `affiliate_results` (one row per link
and day), `affiliate_places` (url unique, name, rules, has_account, last_used).

Logins and tools:

- `AccountStore` accepts the scope `affiliate` without an event type of that name and labels it "Affiliate".
  A job whose payload has `login_scope == "affiliate"` sees affiliate logins and shared ones, never an event
  type's; event jobs never see affiliate logins. `save_new_login` files new logins under the job's scope.
- `check_inbox` reads `AffiliateMailbox` for such a job, with the same codes-and-links filter as today.
- The Chrome tools refuse to open any URL in `payload.never_open` (compared with `normalize_link`), with the
  message "That is one of Joe's own referral links. Never open it; signing up through it is fraud."
- API: `GET /api/affiliate/mailbox`, `POST /api/affiliate/mailbox` (body `{address, imap_host, imap_port,
  imap_username?, password?}`, same answer shape as GET), `POST /api/affiliate/mailbox/test` (like the event
  type's test-email route). Document them in `API.md`.

- [ ] **Step 1: Write the failing tests:** `test_config_missing_names_the_file`, `test_config_rejects_unknown_key`,
  `test_same_link_one_row` (trailing slash, host case; query string kept and distinct queries distinct),
  `test_requeue_reactivates_and_updates`, `test_ceiling_counts_every_link` (two links, one profile, one day),
  `test_free_profiles_ignores_dropped_posts`, `test_due_links_longest_waiting_first`,
  `test_finish_run_ok_and_not_ok` (every week → 7 days on at `run_hour` London time, across the March clock
  change; not ok → tomorrow), `test_weekly_summary_empty_and_filled`, `test_mailbox_password_only_in_keychain`,
  `test_check_inbox_without_mailbox`, `test_affiliate_logins_are_separate` (both directions),
  `test_never_open_refuses_own_link`, `test_mailbox_api_round_trip`.
- [ ] **Step 2: Run them, see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the whole Task Agent suite, all green; `ruff check src tests` clean if ruff is in the venv.**

### Task 3: Task Agent — the two task types, the schedule, the API, Telegram

**Files:**
- Create: `task-agent/src/task_agent/tasks/affiliate.py`
- Modify: `tasks/__init__.py`, `templates.py`, `worker.py`, `api.py`, `telegram/notify.py`, `README.md`, `API.md`
- Test: `task-agent/tests/test_affiliate_tasks.py`

**Interfaces:**
- Consumes: everything Task 2 produces; the engine routes of Task 1 through `SocialClient`
  (`await client.post("/ready-posts", {...}, http_timeout=config.engine_timeout_seconds)`).
- Produces (for Task 4), all under `x-api-key` like the other routes:
  - `GET /api/affiliate/links` → `{"links": [Link], "frequencies": [str]}`; `Link` = `{id, link, programme,
    about, my_experience, how_often, profiles: [str], status, status_reason, last_run, next_run, referrals,
    paid_referrals, posts, listings}`
  - `GET /api/affiliate/links/{id}` → `{"link": Link, "brief": object | null, "notes": [{kind, text, created_at,
    job_id}], "actions": [{id, kind, where, angle, format, tone, text, link_in, scheduled_for, status, note,
    result_url, metrics, created_at, job_id}], "results": [{day, referrals, paid_referrals}],
    "places": [{name, url, rules, has_account, last_used}]}` (`where` is the profile's or place's name)
  - `POST /api/affiliate/links/{id}`, body `{status?: "active" | "paused", how_often?: str}` → `{"link": Link}`
  - Template fields may carry `"multiple": true` beside `options`; the New task form then sends the ticked
    values in one string joined with commas.

**`promote_link` (planning job):**

- Payload `LinkPayload`: `brief` (the filled-in template text), `link` (https only), `about`, `my_experience`,
  `how_often` (a key of `frequencies`), `profiles: list[str]` (comma string accepted; may be empty).
- Built-in template `promote-affiliate-link`, "Promote an affiliate link", task type `promote_link`, prompt
  `Promote this affiliate link: {link}. About it: {about?} My experience: {my_experience?} How often: {how_often=every day}. Profiles: {profiles?}`.
  `how_often` options come from the config; `profiles` options are the Joe Bains brand's enabled channels from
  the engine minus `excluded_providers`, labelled "Network: name", with `multiple: true` and the default set to
  those not in `unticked_providers`. If the engine can't be reached the field shows no choices and the task still
  queues. Add `promote_link` to `TEMPLATE_TYPES`; labels in `templates.LABELS`.
- `on_start`: load the config; `upsert_link` (`update` only when Joe queued it, i.e. `created_by` is not
  `affiliate-schedule`); a scheduled run for a link that is no longer active is cancelled; fetch the link with
  `web.fetch_text` (no Chrome): if it doesn't load, `finish_run(ok=False)` and cancel with the reason; otherwise
  `save_offer_text`.
- `prepare`: refresh numbers (for every `open_post_actions` row ask `GET /posts/{post_id}`, store status and
  metrics), then build the first prompt: the brief (or "first run: write it"), every `learned` note, the last
  `next` note, the latest `recent_actions` actions with their numbers, sign-ups over time, the profiles free
  today (name, network, length limit, first comment allowed, picture needed, ad label), the places already known
  and whether a new sign-up is allowed this run. Cut to `notebook_chars`, oldest dropped first.
- Tools: `web_search`, `fetch_page`, the Chrome read tools (`b.READ_TOOLS`), `ask_grok(question)` (engine `/ask`;
  its docstring says it has no live knowledge). No typing, no logins.
- Output `LinkPlan`: `brief: Brief | None` (`programme, offer, who_qualifies, new_person_gets, joe_gets, bans,
  public_sharing_allowed: bool, dashboard_url, terms_url`), `offer_ended: bool`, `ended_reason`,
  `referrals: int | None`, `paid_referrals: int | None`, `posts: list[PlannedPost]` (`channel_id, angle, format,
  tone, text, link_in: "post" | "first_comment", image_prompt`), `place: OutsidePlace | None` (`name, url, rules,
  why`), `learned`, `ideas`, `next_steps`.
- The model never writes the link or the ad label; code adds them. `final_text(post, link, label, position) ->
  tuple[str, str]` returns (text, first comment): label first or last per config; the link on its own last line,
  or as the first comment; a link the model wrote anyway is not added twice.
- Output validator (raise `ModelRetry` with what to fix): a brief is required on the first run; each post's
  channel is in today's free profiles and used once; the final text fits the channel; a first comment only where
  allowed; a picture description where one is needed; every money amount or percentage in the text appears in
  the offer text, the terms page (fetch `brief.terms_url` once and add it to the stored offer text), "About it"
  or "My experience"; no first-person "I earned / made / got paid" wording when "My experience" is empty; the
  text is not one already used for this link; the place's site came up in this job's searches or pages (reuse
  `_seen` / `_known` from `tasks/promote.py`) and is not the link's own site.
- `on_finish`: not done → `finish_run(ok=False)`. Done, and `has_actions(job.id)` → return. Otherwise save the
  brief, notes and result; `offer_ended` → status `ended` plus a `notice`; `public_sharing_allowed` false →
  `paused` plus a `notice`; in both cases post nothing. Else send each post to the engine with
  `dedupe_key=f"affiliate:{job.id}:{channel_id}"` and today's date; on `no_time` try tomorrow when that profile
  is free tomorrow; record every post as an action (`scheduled` with the engine's date, or `dropped` with the
  reason; an unreachable engine drops them all). For the place: `upsert_place`, a `promotion_targets` row
  (`kind="listing"`, `promotion_id` = this job) and a `promote_link_post` child job, unless it would be a new
  sign-up and `max_new_signups_per_run` is 0. Then `finish_run(ok=True)`.

**`promote_link_post` (one outside place):** payload `LinkPlacePayload` (`target_id, promotion_id, link_id,
action_id, name, url, rules, why, link, programme, offer, about, signup_email, listing_url, never_open: list[str],
login_scope = "affiliate", resumed_after_joe`). Tools, output type (`PlaceResult`), output check and start hook
are the event poster's (`promote.py`), shared not copied. Instructions: read the site's rules first and skip if
referral links aren't welcome; one live listing per link per place (update `listing_url`, don't repost); sign up
only with Joe's real name and the agent's mailbox, saving the login first; never open any of Joe's referral
links; ask Joe for a phone code, payment, ID or a check it can't pass; never pay. `on_finish` calls the event
poster's `place_finished`, then updates the action and the place (`has_account`, `last_used`, listing address).
`max_steps` / `max_minutes` come from the config (`TaskSpec` values are read when the job runs, so resolve them
there, not at import).

**Schedule:** `Worker.queue_due_links()` on the existing scheduler every `check_seconds`: for each `due_links`
row, if no ticked profile is free today and the link has profiles, move `next_run` to tomorrow; else enqueue a
`promote_link` job (`created_by="affiliate-schedule"`, `idempotency_key=f"affiliate:{link_id}:{local date}"`).
A config error is logged once per tick and never stops the worker.

**API and Telegram:** the three link routes above; `GET /api/jobs/{id}` shows a `promote_link` job's places like
an event promotion's; child `promote_link_post` jobs stay out of the "task finished" messages as event children
do; `Notifier.tick` sends unsent `notice` notes; the Monday review sends `weekly_summary` as one more message
when it isn't empty.

- [ ] **Step 1: Write the failing tests** (model stubbed with pydantic-ai's test/function model as the existing
  task tests do; engine stubbed with `httpx.MockTransport`):
  `test_template_builds_payload_with_ticks`, `test_template_queues_when_engine_is_down`,
  `test_link_without_profiles`, `test_final_text_adds_link_and_label_once` (both positions, both link places),
  `test_plan_rejects_channel_that_is_not_free`, `test_plan_rejects_unknown_money_figure` and
  `test_plan_accepts_figure_from_terms_page`, `test_plan_rejects_first_person_earnings_without_experience`,
  `test_plan_rejects_reused_text`, `test_plan_rejects_text_over_limit_after_label_and_link`,
  `test_finish_sends_posts_and_records_actions`, `test_finish_twice_posts_once`,
  `test_engine_down_drops_posts_and_reschedules`, `test_no_time_today_moves_to_tomorrow`,
  `test_offer_ended_posts_nothing_and_notifies`, `test_sharing_not_allowed_pauses`,
  `test_place_job_is_queued_with_never_open`, `test_place_finish_updates_action_and_place`,
  `test_dead_link_skips_run_until_tomorrow`, `test_schedule_queues_due_link_once`,
  `test_schedule_moves_link_when_no_profile_free`, `test_links_api_list_detail_pause_resume_frequency`,
  `test_weekly_review_has_affiliate_section`.
- [ ] **Step 2: Run them, see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Whole Task Agent suite green; `ruff check` clean if available.**
- [ ] **Step 5: `README.md`:** an "Affiliate links" section (what it does, the config file, the mailbox, the
  ceiling, how to pause). `API.md`: the routes and the `multiple` field flag.

### Task 4: Admin app — Affiliate links page, tick boxes, mailbox

**Files:**
- Create: `ai-blog-generator-app/app/routes/app.agent.affiliate.tsx`
- Modify: `app/routes/app.agent.tsx` (nav entry "Affiliate links" after "Templates"), `app.agent.new.tsx`
  (tick boxes), `app.agent.settings.tsx` (mailbox section), `app/lib/task-agent.types.ts` and the Task Agent
  client in `app/lib/`

**Interfaces:** consumes the routes in Task 2 (mailbox) and Task 3 (links, `multiple` fields), exactly as written.

- [ ] **Step 1: Types and client functions** for the five routes.
- [ ] **Step 2: Affiliate links page.** A table: programme (or the link's site until the first run names it),
  how often (a select that saves on change), last run, next run, sign-ups, status, Pause / Resume. Opening a row
  (`?link=<id>`) shows its notebook underneath: the brief, what it learned, what it intends next, its posts and
  listings with their numbers, sign-ups by date, and the outside places. Empty state: "No affiliate links yet.
  Start one from New task → Promote an affiliate link." Use the page's existing components and classes.
- [ ] **Step 3: New task page.** A field with `multiple` renders one tick box per option (ticked from the
  field's default or a cloned task's value), inside a `fieldset` with the label as its `legend`; the action joins
  the ticked values with commas. No options → the note "No profiles are connected yet." and the task still sends.
- [ ] **Step 4: Settings page.** "Affiliate mailbox" section modelled on the email account section: address,
  IMAP host, port, username (optional), password (never shown back; "saved" when `has_password`), Save and
  "Test the mailbox", with the line "Read only: the agent uses it for sign-up codes and can't send from it."
- [ ] **Step 5: `npm run typecheck && npm run lint` clean; `npm run build` succeeds.**
