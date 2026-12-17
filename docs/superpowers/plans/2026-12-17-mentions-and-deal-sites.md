# Mentions engine and coupon-site code — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A daily Task Agent run that finds journalist requests and gift guides, drafts pitches for 1–3 shop
products, and emails each one from info@bioluxelab.com only after Joe taps Send on Telegram. Plus one standing 20%
code submitted once to three US coupon sites.

**Architecture:** The Social Engine gets one small route module (`/mentions/...`) for the catalogue with GBP and USD
prices, the shop's claim check, backlink saving and UTM visit counts. The Task Agent gets a `find_mentions` task type
modelled on `promote_link`: code gathers requests (inbox digests, Bluesky), the model writes pitches, code checks
them, and `on_finish` stores them in a notebook. Telegram cards do the sending. Part 1 needs no new code: Claude
creates the code with the existing discount helper and fills the three forms in Chrome.

**Tech Stack:** Python 3, FastAPI (Social Engine), pydantic-ai + SQLite + APScheduler (Task Agent), smtplib/imaplib,
httpx, Telegram Bot API, pytest + respx.

**Spec:** `docs/superpowers/specs/2026-12-17-mentions-and-deal-sites-design.md`

## Global Constraints

- Nothing is emailed without Joe tapping **Send** on that pitch's Telegram card. No automatic sends, follow-ups included.
- The agent never logs in to HARO, SourceBottle, Qwoted or X, and never posts or replies on Bluesky (it only reads `api.bsky.app` search).
- A pitch goes only to an address the place itself publishes for this purpose (the request's own text or a page read this run). No guessed addresses.
- No free products, samples or paid placements. A sample request → Telegram note to Joe, no pitch.
- From name `Joe Bains`; sign-off `Joe Bains` / `Founder, Bio Luxe Lab` / `bioluxelab.com`; every email carries an opt-out line.
- Prices are quoted in the outlet's market only: GB → GBP from the catalogue, US → USD from `services/social_engine/markets.py`.
- Every setting lives in `task-agent/config/mentions.json`; no values in code, not even fallbacks. Claim rules stay in Social Autopilot's settings.
- Product links carry `utm_source=<place domain>&utm_medium=<config utm_medium>`; coupon-site links carry `utm_medium=<config deal_medium>`.
- Never print secrets (`docs/emails.md`, `.env`, Keychain values). Mailbox password lives only in the Keychain (`mentions:mailbox`).
- The design calls the owner Joe; user-visible text uses no pronouns for Joe.

## Review Focus

1. **Joe taps Send twice, or taps Send on an expired card** → exactly one email, or none. Pinned in Task 4 (`test_send_twice_sends_once`, `test_expired_card_does_not_send`).
2. **A reply is an out-of-office, or contains "unsubscribe" / "remove me" / "not interested"** → out-of-office leaves the pitch `sent`; opt-out wording always blocks the address, whatever the model said. Pinned in Task 3 (`test_opt_out_words_block_even_if_model_says_question`).
3. **A HARO digest is long (dozens of requests)** → each request in the prompt is cut to `max_request_chars`, and the prompt stays within budget. Pinned in Task 3 (`test_digest_split_and_trimmed`).
4. **A request takes answers only through the service's website** → the pitch has `answer_url` and no email, the card says paste it there with Done / Skip, and nothing is emailed. Pinned in Task 4 (`test_paste_card_done_marks_sent_without_email`).
5. **The info@ password is missing or wrong** → the scheduler doesn't queue runs and logs why; a Send tap shows the mail error and leaves the pitch waiting. Pinned in Task 5 (`test_no_password_no_run`) and Task 4 (`test_send_error_keeps_waiting`).

---

### Task 1: Social Engine `/mentions` routes

**Files:**
- Create: `ai-blog-generator-python-server/routes/social_engine/mentions.py`
- Modify: `ai-blog-generator-python-server/routes/social_engine/__init__.py` (add to `ROUTERS`)
- Test: `ai-blog-generator-python-server/test_social_engine_mentions.py`

**Interfaces:**
- Produces (all under `/api/social-engine`, `Depends(require_api_key)`, `store_id` resolved with `resolve_store_id`):
  - `GET /mentions/catalogue?store_id=` → `{"products": [{"product_id": str, "title": str, "url": str, "type": str, "tags": [str], "summary": str, "prices": {"GBP"?: float, "USD"?: float}}]}`. Only ACTIVE, available, not deleted, not in `settings.content.excluded_product_ids`. The store-currency price comes from `price_min` and `currency`. USD comes from `markets.us_prices` and only for products whose `markets_json` includes `"US"`. `summary` is the plain-text description cut to 400 characters.
  - `POST /mentions/check-text` body `{store_id, text}` → `{"ok": bool, "issues": [str]}`. It runs the same checks promo text gets in `services/social_engine/ai/decisions.py:486`: `claim_issues(text, "", "pitch", health=…)` plus `find_terms(text, <captions.banned_terms>)`. Mirror that call exactly, including the health flag.
  - `POST /mentions/backlink` body `{store_id, id?, prospect_url, contact_email, target_url, status, link_url?, notes?}` → `{"id": str}` via `db.upsert_backlink_prospect` with `relationship_type="outreach"` and `domain` taken from the URL host without `www.` (as `routes/seo_growth_api.py:293` does).
  - `GET /mentions/visits?store_id&days=7&mediums=pitch,deal` → `{"rows": [{"utm_medium", "utm_source", "sessions": int}]}` from ShopifyQL `FROM sessions` using `store_results._query`, `_SHOW` and `_PEOPLE` with `AND utm_medium IN (...)` `GROUP BY utm_medium, utm_source SINCE -{days}d`. Each medium is cleaned with `_SAFE_VALUE`; an empty result after cleaning → 422.

- [ ] **Step 1: Write failing tests** in `test_social_engine_mentions.py`, following the stubbing in the existing `test_social_engine_*.py` files (temp DB, stubbed Shopify):
  - `test_catalogue_leaves_out_excluded_and_unavailable`: 3 products (one excluded, one `available=0`) → one row; it has `prices["GBP"] == 29.99`.
  - `test_catalogue_adds_usd_only_for_us_market`: stub `markets.us_prices` → `{pid: {...39.0}}`; a product with `markets_json=["GB"]` has no `"USD"`.
  - `test_check_text_flags_claim_and_banned_term`: `"This cures anxiety"` → `ok False` and a claim issue; a banned term from settings → named in the issues; `"A calm evening ritual"` → `ok True`.
  - `test_backlink_saves_outreach_row`: POST → row in `seo_backlink_prospects` with `relationship_type == "outreach"`, `domain == "example.com"` for `https://www.example.com/gifts`.
  - `test_visits_query_uses_clean_mediums`: capture the query passed to `_query`; it contains `utm_medium IN ('pitch', 'deal')`; `mediums="';drop"` → 422.
- [ ] **Step 2: Run** `cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q test_social_engine_mentions.py` → FAIL (404 / import error).
- [ ] **Step 3: Implement** `routes/social_engine/mentions.py` and register `mentions_router` in `ROUTERS`.
- [ ] **Step 4: Run** the same command → PASS. Then the whole suite: `../.venv/bin/python -m pytest -q` → no new failures.
- [ ] **Step 5: Commit** `git commit -m "Social Engine: /mentions routes (catalogue, claim check, backlink, visits)"`

---

### Task 2: Task Agent settings, notebook, pitch text and mailbox

**Files:**
- Create: `task-agent/config/mentions.json`, `task-agent/src/task_agent/mentions.py`
- Modify: `task-agent/src/task_agent/db.py` (append tables to `SCHEMA`)
- Test: `task-agent/tests/test_mentions.py`

**Interfaces:**
- Produces in `task_agent.mentions`:
  - `class MentionsError(ValueError)`
  - `class MentionsConfig(BaseModel)` (every key required, `extra="forbid"`): `store_id: str`, `shop_url: str`, `run_hour: int`, `timezone: str`, `pitches_per_day: int`, `card_days: int`, `follow_up_days: int`, `place_gap_days: int`, `max_words: int`, `max_request_chars: int`, `inbox_days: int`, `utm_medium: str`, `deal_medium: str`, `sender: Sender` (`name`, `title`, `site`, `address`, `imap_host`, `imap_port`, `smtp_host`, `smtp_port`, `sent_folder`), `opt_out_line: str`, `follow_up_text: str`, `opt_out_words: list[str]`, `digest_senders: list[str]`, `bluesky: Bluesky` (`search_url`, `queries: list[str]`, `days: int`, `limit: int`), `limits: RunLimits` (reuse `task_agent.affiliate.RunLimits`).
  - `def load_config(path: Path | None = None) -> MentionsConfig`: same error style as `affiliate.load_config`.
  - `def compose(draft: str, products: list[dict], place_domain: str, config: MentionsConfig) -> str`: draft, blank line, one `"<title>: <url>?utm_source=<domain>&utm_medium=<utm_medium>"` line per product (use `&` when the URL already has `?`), blank line, signature (`sender.name`, `sender.title`, `sender.site`), blank line, `opt_out_line`.
  - `class MentionStore(store: JobStore, config: MentionsConfig)` with: `add_pitch(job_id: int, pitch: dict) -> int`, `get(pitch_id) -> dict`, `waiting() -> list[dict]`, `claim_for_send(pitch_id) -> dict | None` (atomic `waiting → sending`; None if not waiting), `mark_sent(pitch_id, message_id: str, backlink_id: str = "")`, `release(pitch_id, error: str)` (`sending → waiting`, keeps `last_error`), `decide(pitch_id, status: str)`, `set_draft(pitch_id, draft: str)`, `expire_old(now: datetime) -> list[int]`, `due_follow_ups(now) -> list[dict]`, `add_follow_up(parent: dict) -> int`, `by_message_id(ids: Iterable[str]) -> dict[str, dict]`, `record_reply(pitch_id, kind, summary, suggested, live_url) -> None`, `block(value: str, reason: str)`, `is_blocked(email_or_domain: str) -> bool` (it checks the address and its domain), `recent_domains(days: int, now) -> set[str]`, `sent_today(today: date) -> int`, `offer(job_id, keys: list[str]) -> list[str]` (inserts unseen keys for this job; returns the keys free for it: new ones, or ones this job already holds), `settle(job_id, done: bool)` (done → keep; failed → delete this job's undone keys), `week(now) -> dict[str, int]` (`sent`, `replies`, `live` in the last 7 days).
  - `class Mailbox(config: MentionsConfig)`: `has_password() -> bool`, `save_password(pw: str)`, `test() -> str` (IMAP login + SMTP login + `LIST`, returns the folder names), `async send(to: str, subject: str, body: str, *, in_reply_to: str = "") -> str` (returns the Message-ID; `make_msgid(domain=<address domain>)`, `formataddr((sender.name, sender.address))`, `In-Reply-To`/`References` when given, then IMAP `APPEND` to `sender.sent_folder`; blocking I/O in `asyncio.to_thread`; TLS via `task_agent.tls.tls_context()` the way `email_account._check_smtp` does), `async recent(days: int) -> list[dict]` (`message_id`, `in_reply_to`, `references: list[str]`, `from_addr`, `from_domain`, `subject`, `date`, `text`: the plain text part; reuse the IMAP parsing from `event_types` if it fits, otherwise mirror `AffiliateMailbox.recent`).
- Tables appended to `SCHEMA`:
  - `mention_pitches(id PK, job_id, parent_id, kind TEXT 'pitch'|'follow_up', source TEXT 'request'|'guide', request_key, place_name, place_url, domain, contact_email, answer_url, market TEXT 'GB'|'US', products_json, subject, draft, why, status TEXT, last_error, message_id, backlink_id, reply_kind, reply_summary, reply_suggested, live_url, created_at, decided_at, sent_at, replied_at, updated_at)`.
  - Status values: `waiting`, `sending`, `sent`, `skipped`, `expired`, `replied`, `declined`, `live`.
  - `mention_blocked(value PK, reason, created_at)`
  - `mention_seen(key PK, job_id, done INTEGER, created_at)`

- [ ] **Step 1: Write failing tests** in `tests/test_mentions.py` (use the `store` fixture and the conftest `MemoryKeyring`; config from a dict fixture `CONFIG` that test files share):
  - `test_config_requires_every_key`: drop `run_hour` → `MentionsError` naming `run_hour`.
  - `test_compose_adds_links_signature_and_opt_out`: two products; output has both URLs with `utm_source=example.com&utm_medium=pitch`; it ends with `opt_out_line`; the signature lines are in order.
  - `test_claim_for_send_is_atomic`: second `claim_for_send` → `None`.
  - `test_expire_old_after_card_days`: waiting pitch created 4 days ago with `card_days=3` → expired; 2 days → still waiting.
  - `test_follow_up_due_once`: sent 8 days ago, `follow_up_days=7` → one due; after `add_follow_up` → none due; a replied pitch → none due.
  - `test_block_covers_domain`: `block("editor@mag.co.uk")`, `block("blog.com")` → `is_blocked("x@blog.com")` and `is_blocked("editor@mag.co.uk")` both True.
  - `test_offer_and_settle`: job 1 offers `a,b` → both; job 2 offers `b,c` → `c` only; `settle(1, done=False)` → job 3 gets `a`.
  - `test_send_builds_headers` (patch `smtplib.SMTP_SSL` and `imaplib.IMAP4_SSL` with fakes): From is `Joe Bains <info@bioluxelab.com>`; `In-Reply-To` is set when given; the message is appended to `sender.sent_folder`; the Message-ID is returned.
- [ ] **Step 2: Run** `cd task-agent && .venv/bin/python -m pytest -q tests/test_mentions.py` → FAIL (import error).
- [ ] **Step 3: Write `config/mentions.json`** with: `store_id "store_1"`, `shop_url "https://bioluxelab.com"`, `run_hour 8`, `timezone "Europe/London"`, `pitches_per_day 3`, `card_days 3`, `follow_up_days 7`, `place_gap_days 90`, `max_words 180`, `max_request_chars 1500`, `inbox_days 3`, `utm_medium "pitch"`, `deal_medium "deal"`, sender `Joe Bains` / `Founder, Bio Luxe Lab` / `bioluxelab.com` / `info@bioluxelab.com`. The IMAP/SMTP host and ports are the same as the agent's current mailbox row in `email_account`; `sent_folder` is found in Task 6 and set to `"Sent"` until then. Also `opt_out_line`, a short polite `follow_up_text`, `opt_out_words ["unsubscribe","remove me","stop emailing","not interested","no thanks","take me off"]`, `digest_senders ["helpareporter.com","sourcebottle.com"]`, bluesky `{search_url "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts", queries ["#journorequest","#prrequest"], days 3, limit 50}`, and `limits` copied from the planner limits in `config/affiliate.json`.
- [ ] **Step 4: Implement** `mentions.py` and the tables → tests PASS. Run the full suite: `.venv/bin/python -m pytest -q` and `.venv/bin/ruff check src tests`.
- [ ] **Step 5: Commit** `git commit -m "Task Agent: mentions settings, notebook, pitch text and info@ mailbox"`

---

### Task 3: Requests, replies and the `find_mentions` run

**Files:**
- Create: `task-agent/src/task_agent/tasks/mentions.py`
- Modify: `task-agent/src/task_agent/tasks/base.py` (add `context: dict[str, Any] = field(default_factory=dict)` to `JobDeps`, comment: "data a task's prepare step hands to its checks"), `task-agent/src/task_agent/tasks/__init__.py` (register `FIND_MENTIONS`, not in `TEMPLATE_TYPES`), `task-agent/src/task_agent/social.py` only if a helper is missing.
- Test: `task-agent/tests/test_mentions_run.py`

**Interfaces:**
- Consumes: Task 1 endpoints through `SocialClient`, everything in Task 2.
- Produces in `task_agent.tasks.mentions`:
  - `async def bluesky_requests(config, http: httpx.AsyncClient, now: datetime) -> list[dict]`: one GET per query with `q`, `sort=latest`, `limit`. It keeps posts from the last `bluesky.days` days. Each item: `{"key": "bsky:<uri>", "source": "bluesky", "url": <bsky.app post link>, "text": <post text + external links, cut to max_request_chars>}`.
  - `def digest_requests(mails: list[dict], config) -> list[dict]`: mails whose `from_domain` ends with a `digest_senders` entry. A digest is split into requests on the separator lines the services use: horizontal rules or numbered headings; fall back to the whole mail. Each piece is cut to `max_request_chars`. Key `mail:<message_id>:<n>`, source `digest`.
  - `def reply_mails(mails, notebook) -> list[dict]`: mails whose `in_reply_to`/`references` match a sent pitch's `message_id` → `{"key": "reply:<message_id>", "pitch": <pitch row>, "mail": <mail>}`.
  - `class MentionsPayload(BaseModel)`: `day: str` (ISO date).
  - `class PitchDraft(BaseModel)`: `source: Literal["request","guide"]`, `request_key: str = ""`, `place_name` (≤120), `place_url`, `contact_email: str = ""`, `answer_url: str = ""` (a page on the request service where the answer is pasted), `contact_source_url`, `market: Literal["GB","US"]`, `product_ids: list[str]` (1–3), `subject` (≤120), `body` (≤2000; no links, signature or opt-out: code adds them), `why` (≤300). Exactly one of `contact_email` / `answer_url`.
  - `class ReplyNote(BaseModel)`: `key: str`, `kind: Literal["interested","question","declined","auto_reply","published","sample_request"]`, `summary` (≤400), `suggested_answer: str = ""` (≤1500), `live_url: str = ""`.
  - `class MentionPlan(BaseModel)`: `pitches: list[PitchDraft]`, `replies: list[ReplyNote] = []`.
  - `async def read_page(ctx, url: str) -> str`: like `research.fetch_page`, and also stores the text in `ctx.deps.context["pages"][normalize_url(final_url)]`.
  - `def pitch_problems(draft: PitchDraft | dict, catalogue: dict[str, dict], config) -> list[str]`: code-only checks, shared with the Telegram edit. Product ids exist and have a price in the market's currency (`GB → "GBP"`, `US → "USD"`). Every money figure in subject + body (`tasks.affiliate.figures`) equals a chosen product's price in that currency. No `%` figures. No number next to `review|rating|stars`. No `http`/`www.` in subject or body. Word count ≤ `max_words`.
  - `async def check_mention_plan(ctx, plan) -> MentionPlan`: everything above, plus:
    - at most `pitches_per_day - sent_today` pitches;
    - `request_key` is one offered this run;
    - `contact_email` appears, case-insensitive, in the offered request text or in `context["pages"][contact_source_url]`;
    - the address is not blocked;
    - the domain is not in `recent_domains(place_gap_days)` and is not repeated within the plan;
    - `/mentions/check-text` passes for subject + body;
    - every reply `key` was offered.

    Round 1 raises `ModelRetry` with every problem listed. Round 2 (`context["round"]`) drops the failing pitches and logs them instead.
  - `async def prepare_mentions(deps, payload) -> str`: loads the config, the catalogue (`GET /mentions/catalogue`), `Mailbox.recent(inbox_days)`, digests + Bluesky (offered through `notebook.offer(job.id, keys)`), replies (offered the same way), blocked count, recent domains and pitches left today. It stores `catalogue`, `requests`, `replies` and `pages={}` in `deps.context`. It returns the prompt text: catalogue rows, requests and replies each in `<untrusted_data source="...">` blocks, and the rules. With 0 pitches left and no replies, it returns a prompt asking only for an empty plan.
  - `async def mentions_finished(fin: Finish) -> None`:
    - On `done`: re-fetch the catalogue. For each pitch, `add_pitch` with `products_json` = `[{id, title, url}]` and `draft` = body. For each reply note, `record_reply`: `declined` → `block(from address)`; `published` → status `live` + `POST /mentions/backlink` status `won`; `auto_reply` → status unchanged; `sample_request` → no reply-status change, summary flagged for Telegram. Code also blocks when the reply text contains any of `opt_out_words`, whatever `kind` is.
    - Then: `expire_old`; `add_follow_up` for every `due_follow_ups`; a live check for `guide` pitches sent in the last 60 days that are not yet live (fetch `place_url`, look for the shop's host → `live` + backlink `won`); `settle(job, done=True)`.
    - On any other status: `settle(job, done=False)`.
  - `FIND_MENTIONS = TaskSpec(type="find_mentions", tools=(Tool(web_search), Tool(read_page)), prepare=prepare_mentions, on_finish=mentions_finished, configure=<adds check_mention_plan as output validator>, limits=lambda: load_config().limits, uses_browser=False, ...)`. The instructions tell the model:
    - pick real fits from the catalogue;
    - answer what the request asks;
    - stay short and plain, no hype, no health claims;
    - never offer free products; a request wanting samples is skipped;
    - search gift guides and "best X" roundups for UK and US by writing the country into the query;
    - only use an address the place publishes for pitches.

- [ ] **Step 1: Write failing tests** in `tests/test_mentions_run.py` (respx for the Social Engine and Bluesky; a fake mailbox; no real model; `check_mention_plan` called directly with a `RunContext`-like object as `test_affiliate_tasks.py` does):
  - `test_bluesky_keeps_recent_posts_only`
  - `test_digest_split_and_trimmed`: a 40-request digest from `helpareporter.com` → 40 requests, each ≤ `max_request_chars`; a mail from another sender → none.
  - `test_reply_matched_by_references`: a reply from a different address whose `References` holds a pitch's Message-ID → matched.
  - `test_plan_rejects_unpublished_address`: the email is not in the request text or a page read → `ModelRetry` naming it.
  - `test_plan_rejects_wrong_price_and_percent`: `£25` when the price is `29.99` → problem; `£29.99` → ok; `20% off` → problem; a US pitch quoting `£29.99` → problem.
  - `test_plan_rejects_blocked_and_recent_domain`
  - `test_plan_round_two_drops_bad_pitches`: second round → returns the plan without the bad pitch, no raise.
  - `test_plan_caps_pitches_per_day`: 2 already sent today, `pitches_per_day=3`, 2 drafted → problem.
  - `test_finish_stores_pitches_and_follow_ups`: a done run → 1 waiting pitch whose `products_json` has titles/urls; an 8-day-old sent pitch → one waiting `follow_up` with `follow_up_text`.
  - `test_opt_out_words_block_even_if_model_says_question`: reply text "please remove me" with kind `question` → address blocked, status `declined`.
  - `test_auto_reply_keeps_sent`
  - `test_failed_run_releases_offered_requests`: failed finish → the next job is offered the same keys again.
  - `test_guide_live_check_saves_backlink`: the guide page contains `bioluxelab.com/products/x` → status `live`, backlink POST with `status "won"`.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest -q tests/test_mentions_run.py` → FAIL.
- [ ] **Step 3: Implement** `tasks/mentions.py`, the `JobDeps.context` field and the registry entry.
- [ ] **Step 4: Run** the file → PASS; full suite + ruff → no new failures.
- [ ] **Step 5: Commit** `git commit -m "Task Agent: find_mentions run (requests, replies, pitch checks)"`

---

### Task 4: Telegram — pitch cards, Send/Skip, edit by reply, reply notes, weekly line

**Files:**
- Modify: `task-agent/src/task_agent/telegram/notify.py` (two steps in `tick`, one line in `weekly_review`), `task-agent/src/task_agent/telegram/bot.py` (`handle_button` for `mention:`, a reply-to-card check in `handle_update` before free text goes to the assistant), `task-agent/src/task_agent/telegram/store.py` (`card_for_message(kind, chat_id, message_id) -> str | None`, `forget(kind, ref)`)
- Modify: `task-agent/src/task_agent/tasks/mentions.py` (the actions below)
- Test: `task-agent/tests/test_mentions_telegram.py`

**Interfaces:**
- Produces in `task_agent.tasks.mentions`:
  - `def card_text(pitch: dict, config) -> str`: place, source, market, why, then `To: <email>` or `Paste on: <answer_url>`, `Subject:`, then the full composed email. Cut to the Telegram limit.
  - `async def send_pitch(store, settings, pitch_id) -> str`: `claim_for_send`; None → `"Already handled"`. Otherwise `Mailbox.send`, then `mark_sent`, then `POST /mentions/backlink` status `contacted` (store the returned id). Follow-ups reply in the parent's thread (`in_reply_to=parent.message_id`, subject `Re: <parent subject>`). On a mail error → `release(pitch_id, error)` and return the error text. A backlink error doesn't undo the send (log it).
  - `def skip_pitch(store, settings, pitch_id) -> str`, `def done_pitch(store, settings, pitch_id) -> str` (paste cards: `waiting → sent`, no email).
  - `async def edit_pitch(store, settings, pitch_id, text: str) -> list[str]`: runs `pitch_problems` with the new text as the body, and `/mentions/check-text`. Returns problems, or `[]` after `set_draft`.
- Notifier steps:
  - `mention_cards`: each waiting pitch without a `telegram_sent("mention", id)` gets a card. The buttons are `📤 Send` (`mention:<id>:send`) and `⏭ Skip` (`mention:<id>:skip`), or `✅ Done` (`mention:<id>:done`) / Skip for paste cards. Open cards whose pitch is no longer waiting → `finish_card` with the outcome (`⌛ Expired`, `⏭ Skipped`, `✅ Sent`) and `close_card`.
  - `mention_replies`: replied, declined, live or sample-request notes not yet sent (`telegram_sent("mention-reply", id)`) → one message with place, kind, summary and suggested answer, and the line "Answer from the info@ mailbox." A sample request says no samples are offered and leaves the answer to Joe.
- Bot: a reply to an open `mention` card with text → `edit_pitch`. Problems → bot replies listing them. OK → the old card closes and a fresh card is sent (`forget("mention", id)` so `mention_cards` resends).
- Weekly review: `mentions_week()` → `"Mentions: <sent> pitches sent, <replies> replies, <live> live · visits: <pitch> from pitches, <deal> from coupon sites"`. Visits come from `GET /mentions/visits?days=7&mediums=<utm_medium>,<deal_medium>`. A Social Engine error leaves the visits part out.

- [ ] **Step 1: Write failing tests** (fake `TelegramAPI` as in `tests/test_telegram.py`; fake mailbox):
  - `test_card_sent_once_with_send_and_skip`
  - `test_send_twice_sends_once`: two `mention:1:send` callbacks → mailbox `send` called once; card shows ✅ Sent.
  - `test_expired_card_does_not_send`
  - `test_send_error_keeps_waiting`: mailbox raises `SMTPAuthenticationError` → pitch `waiting`, `last_error` set, the callback answer shows the error.
  - `test_follow_up_threads_on_parent`: `in_reply_to` == the parent's Message-ID, subject `Re: …`.
  - `test_paste_card_done_marks_sent_without_email`
  - `test_reply_to_card_edits_pitch`: a reply with a wrong price → bot lists the problem, draft unchanged; a clean reply → draft replaced and a new card sent.
  - `test_reply_note_sent_once`
  - `test_weekly_line_counts_and_visits`
- [ ] **Step 2: Run** `.venv/bin/python -m pytest -q tests/test_mentions_telegram.py` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file → PASS; full suite + ruff.
- [ ] **Step 5: Commit** `git commit -m "Task Agent: pitch cards on Telegram (send, skip, edit by reply, replies, weekly line)"`

---

### Task 5: Daily schedule, mailbox command, docs

**Files:**
- Modify: `task-agent/src/task_agent/worker.py` (`queue_due_mentions`, called from the same interval job as `queue_due_links`), `task-agent/src/task_agent/cli.py` (`mentions-mailbox` subcommand), `task-agent/README.md` (a "Mentions" section), `docs/superpowers/specs/2026-12-17-mentions-and-deal-sites-design.md` (status line)
- Test: `task-agent/tests/test_mentions_schedule.py`

**Interfaces:**
- `Worker.queue_due_mentions() -> int | None`: at or after `run_hour` local time (`timezone`), if no job has idempotency key `mentions:<date>`, queue `find_mentions` with `{"day": <date>}`, title `"Find mentions <date>"`, and return its id. It returns None (and logs `mentions.skipped` with the reason) when the config can't be read or `Mailbox.has_password()` is false.
- CLI `task-agent mentions-mailbox [--stdin]`: reads the password with `getpass`, or one line from stdin with `--stdin`, so it never shows on screen. It saves it, runs `Mailbox.test()`, and prints "IMAP ok, SMTP ok" plus the folder list. It never prints the password.

- [ ] **Step 1: Write failing tests:** `test_queues_once_per_day_after_run_hour` (07:59 → None; 08:00 → id; again → None), `test_no_password_no_run`, `test_cli_reads_password_from_stdin_and_never_prints_it` (capsys shows no password).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full suite + ruff.
- [ ] **Step 5: README:** what the run does, the config keys, the Keychain name, how to set the mailbox (`.venv/bin/task-agent mentions-mailbox`), how cards work, and that Joe signs up to HARO/SourceBottle with info@. Spec status → "Built 2026-12-17".
- [ ] **Step 6: Commit** `git commit -m "Task Agent: daily mentions run, mailbox command, docs"`

---

### Task 6: Ship and first watched run

- [ ] **Step 1:** Server tests (`cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q`), Task Agent tests + ruff → all pass.
- [ ] **Step 2: Deploy the Social Engine:** `cd ai-blog-generator-app && npm run build`, then `.runtime/m5/venv/bin/python scripts/m5/deploy-release.py --plan`, then `--deploy`. Check: `GET /api/social-engine/mentions/catalogue?store_id=store_1` with the Social Engine key returns ~200 products, some with USD.
- [ ] **Step 3: Mailbox:** pipe the info@ token from `docs/emails.md` into `task-agent mentions-mailbox --stdin` with a script that never echoes it. The output must say IMAP ok, SMTP ok. Set `sender.sent_folder` from the listed folders.
- [ ] **Step 4: Deliverability:** send one test email from info@ to a mail-tester style checker and read the SPF/DKIM verdict. If DKIM is missing, find what the mail server needs and write Joe the exact DNS record to add. Pitches can still be sent meanwhile, since Joe approves each one, but report the spam risk.
- [ ] **Step 5:** Restart the Task Agent: `launchctl kickstart -k gui/$(id -u)/com.joebains.task-agent`. Queue one run now (`.venv/bin/task-agent enqueue find_mentions '{"day": "<today>"}'`) and watch it to the end with `task-agent show <id>`. Check:
  - Bluesky and digest counts;
  - pitches drafted and the check results;
  - cards appear on Telegram.

  Nothing is sent: only Joe taps Send.
- [ ] **Step 6:** `graphify update .`; commit; `git push`.

---

### Task 7: Part 1 — standing 20% code on three US coupon sites (no new code)

- [ ] **Step 1:** Create the code `BIOLUXE20` with the existing helper. Run a one-off script with the production environment (as CLAUDE.md describes), calling `services.social_engine.discounts.ensure_code(store, code="BIOLUXE20", title="Coupon sites 20%", starts_at=now, ends_at=now + 365 days, percent=20)`. Check it shows as active in Shopify via `codeDiscountNodeByCode`. It must not touch the `BIOHACK` test codes.
- [ ] **Step 2:** In Chrome, submit `BIOLUXE20` once each to `retailmenot.com/submit`, `couponfollow.com/submit-code` and `simplycodes.com/submit`. Use the store link with `utm_source=<site>&utm_medium=deal`, the description "20% off everything, once per customer, no minimum", and the expiry date of 17 Dec 2027.
- [ ] **Step 3:** Write the outcome and the renewal date (17 Dec 2027) into the spec's Part 1 and the Task Agent README. Commit.
