# Task Agent API

Private HTTP API served by the worker process (`task-agent worker`) on `http://127.0.0.1:4100`.
The Shopify admin app calls it server-side only; the browser never sees the key.

- Auth: header `x-api-key: <TASK_AGENT_API_KEY>` (same value in `task-agent/.env` and the app's server `.env`).
  Wrong key → 401. No key configured on the Task Agent → 503.
- Errors: `{"detail": "message"}` (400/404/409), or FastAPI's 422 list `{"detail": [{"loc": [...], "msg": "..."}]}`.
- Times are ISO 8601 UTC strings, e.g. `2026-10-30T23:28:00+00:00`.
- Job statuses: `queued`, `running`, `done`, `failed`, `cancelled`. (`waiting_approval` is still accepted as a
  filter and counted, always 0: the approvals queue was removed and nothing sets it.)

## Objects

**JobSummary**
```json
{"id": 3, "type": "research", "title": "…", "status": "done", "priority": 0, "attempts": 1,
 "run_at": "…", "created_at": "…", "started_at": "…|null", "finished_at": "…|null",
 "error": "…|null", "template_key": "research|null", "created_by": "admin|cli",
 "cancel_requested": false, "step_count": 9}
```
**JobDetail** = JobSummary + `"payload": {…}, "result": {…}|null, "tools_allowed": ["web_search", …]`

Research `result`: `{"answer": "…", "key_points": ["…"], "sources": [{"url": "…", "title": "…", "used_for": "…"}],
"confidence": "high|medium|low", "gaps": ["…"]}`. Other task types: render the JSON.

**Step**: `{"n": 1, "tool": "web_search", "args": "<JSON string>", "result_summary": "…", "tokens": 123|null,
"duration_ms": 1400|null, "created_at": "…"}`. A `result_summary` starting `REJECTED:` / `FAILED:` / `DENIED:` is
a step the agent had to redo.

**Template**
```json
{"key": "find-event-listings", "name": "Find places to list an event", "description": "…",
 "task_type": "research", "prompt": "Find {how_many=5} free … {event_name} … {notes?}",
 "defaults": {"min_sources": 3, "context": "…"}, "builtin": true, "enabled": true,
 "fields": [{"name": "how_many", "label": "How many", "required": false, "default": "5"}],
 "updated_at": "…|null"}
```
Placeholders in `prompt`: `{name}` required, `{name?}` optional, `{name=default}` optional with a default.
`fields` is derived from the placeholders (label = humanised name). Built-in templates can't be edited or
deleted, only duplicated.

**TaskType**: `{"type": "research", "summary": "…", "prompt_field": "question"}`

**Account** (a site login)
```json
{"site": "eventbrite", "label": "Eventbrite", "login_url": "https://…", "username": "…",
 "has_password": true, "notes": "", "has_profile": true, "last_login_ok_at": "…|null",
 "login_window_open": false}
```
**Email**
```json
{"username": "", "from_name": "", "imap_host": "", "imap_port": 993, "smtp_host": "", "smtp_port": 587,
 "has_password": false, "last_test_at": "…|null", "last_test_ok": true|false|null, "last_test_message": ""}
```
Passwords are write-only: they go to the macOS Keychain and are never returned.

## Endpoints

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/status` | | `{"worker": {"state": "running\|idle\|paused\|offline", "last_seen_at": "…\|null", "current_job": {"id", "title"}\|null}, "model", "thinking", "counts": {status: n}, "recent_jobs": [JobSummary]}` |
| GET | `/api/jobs` | `?status=a,b&q=&page=1&page_size=20&kept=true` (`kept`: only pinned and daily ones) | `{"jobs": [JobSummary], "total", "page", "page_size", "counts": {status: n}}` |
| GET | `/api/jobs/{id}` | | `{"job": JobDetail, "steps": [Step]}` |
| POST | `/api/jobs` | `{"template_key", "values": {name: value}, "title"?: str, "priority"?: int}` | `{"job": JobSummary, "message"}` |
| POST | `/api/jobs/{id}/edit` | `{"template_key", "values", "title"?, "priority"?}` (as `/api/jobs`) | `{"job", "message"}`: new details for a queued, failed or cancelled job; it keeps its id and is queued again from the start. A done job keeps its result and status: the details are for its next run. 400 while running, or for a template of another task type. |
| POST | `/api/jobs/{id}/again` | | `{"job": the new job, "message"}`: a fresh copy with the same details; the old one keeps its result |
| POST | `/api/jobs/{id}/pin` | `{"pinned": bool}` | `{"job", "message"}` |
| POST | `/api/jobs/{id}/daily` | `{"at": "09:00"}` (UK time; `""` stops it) | `{"job", "message"}`: a fresh copy starts every day at that time |
| POST | `/api/jobs/{id}/cancel` | | `{"job", "message"}` (a running job stops at its next step) |
| POST | `/api/jobs/{id}/retry` | | `{"job", "message"}` (failed/cancelled → queued, starts over) |
| GET | `/api/templates` | | `{"templates": [Template], "task_types": [TaskType]}` |
| POST | `/api/templates/preview` | `{"template_key", "values"}` | `{"title", "prompt", "missing": [field names]}` |
| POST | `/api/templates` | `{"key"?: (update this user template), "name", "description", "task_type", "prompt", "defaults"?: {}, "enabled"?: bool}` | `{"template", "message"}` |
| POST | `/api/templates/{key}/delete` | | `{"message"}` |
| GET | `/api/settings` | | `{"settings": {"llm_model", "llm_thinking", "max_steps", "max_minutes", "max_attempts", "paused"}, "limits": {"max_steps": [min, max], "max_minutes": […], "max_attempts": […]}, "models": [ids], "recommended_model"}` |
| POST | `/api/settings` | any subset of `settings` | `{"settings", "message"}` |
| GET | `/api/accounts` | | `{"accounts": [Account], "email": Email}` |
| POST | `/api/accounts` | `{"site"?: (update), "label", "login_url", "username", "password"?: (blank keeps), "notes"?}` | `{"account", "message"}` |
| POST | `/api/accounts/{site}/delete` | | `{"message"}` (also removes its password and saved browser login) |
| POST | `/api/accounts/{site}/login-window` | | `{"account", "message"}`: opens a visible browser on the Mac with that site's profile; log in by hand (2FA works); closing the window saves the login. 409 if one is already open. |
| POST | `/api/email` | `{"username", "from_name", "imap_host", "imap_port", "smtp_host", "smtp_port", "password"?: (blank keeps)}` | `{"email", "message"}` |
| POST | `/api/email/test` | | `{"ok", "message", "email"}` (logs in to IMAP and SMTP; sends nothing) |

## Telegram

**TelegramStatus**: `{"configured", "bot_username", "owner_username", "linked", "linked_username", "linked_at",
"summary_hour", "social_connected", "last_error"}`. The token is write-only (Keychain `telegram:bot_token`).

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/telegram` | | `{"telegram": TelegramStatus}` |
| POST | `/api/telegram` | `{"token"?: str, "owner_username"?: str}` | `{"telegram", "message"}`. The token is checked with Telegram before saving; a new username unlinks the old account. |
| POST | `/api/telegram/test` | | `{"telegram", "message"}`: sends a test message (needs /start first) |
| POST | `/api/telegram/unlink` | | `{"telegram", "message"}`: the next /start from the username links again |
| POST | `/api/telegram/disconnect` | | `{"telegram", "message"}`: removes the token |

## Event promotion, cloning and the browser

Agents work in Joe's everyday Chrome through the OpenClaw extension (`BROWSER=chrome`, the default), or in a
separate agent profile (`BROWSER=own`, `profiles/shared`).

**JobSummary** also has `"parent_id": int|null`. A promotion's per-place jobs have `parent_id` = the promotion's
job id; `GET /api/jobs` hides them unless `?include_children=1`.

**JobDetail** also has `"template_values": {name: value}|null` (what the task was created with, for Clone; a
title Joe typed is in `"_title"`) and
`"promotion": Promotion|null` (only for `promote_event` jobs).

**Promotion**
```json
{"event": EventDetails|null, "reused_from": 12|null,
 "counts": {"queued": 4, "posted": 3, "needs_you": 1},
 "targets": [Target]}
```
**EventDetails** (all strings except `online`): `{"title", "starts_at" ("2026-11-15T19:00", UK time), "ends_at",
"venue", "address", "town", "online": bool, "online_url", "price", "ticket_url", "organiser", "description",
"category", "image_url"}`.

**Target** (one place to promote on)
```json
{"id": 5, "kind": "listing|group|forum|page", "name": "AllEvents", "url": "https://…", "why": "…",
 "account": "Facebook: joe.bains", "source": "found|reused|own",
 "status": "planned|queued|working|posted|already_listed|needs_you|skipped|failed",
 "job_id": 14|null, "scheduled_at": "…|null", "result_url": "…|null", "note": "…|null",
 "need": {"site": "meetup", "url": "https://…", "reason": "Enter the code Meetup emailed you"}|null,
 "updated_at": "…"}
```
`needs_you`: the page is open in the shared browser on the Mac (and a Telegram card was sent). After Joe finishes
there, `done` puts the place back in the queue straight away; it otherwise waits up to 24 hours, then is skipped.

**Template** `fields[]` items also have `"multiline": bool` (show a textarea: lists of URLs, accounts, notes) and,
for list fields, `"options": [{"value", "label"}]` (show a drop-down). Only `promote_event` templates get options for
`event_type` (a research template's free-text "event_type", e.g. "talk", stays free text).
A field may also have `"multiple": true` beside `options` (show one tick box per option): its `default` is the
ticked values joined with commas, and the form sends the ticked values the same way, in one string. An empty
string means nothing is ticked (the default is not applied again). `promote_link` templates get this for
`profiles`, and plain `options` for `how_often`, whose `default` is the settings file's `default_frequency`
(a task queued with `how_often` empty gets it too). When the Social Engine can't be reached `profiles` has no
options and the task still queues.

`page` targets are the event type's own Facebook/LinkedIn Page (`source` "own"). Promotions never post through
Social Autopilot (it is only for Bio Luxe Lab).

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/api/jobs` | also `"clone_of"?: int` | Cloning a promotion reuses the places that worked last time (and still looks for new ones). |
| POST | `/api/targets/{id}/done` | | `{"target", "message"}`: Joe finished what the site needed (needs_you → queued now) |
| POST | `/api/targets/{id}/skip` | | `{"target", "message"}`: don't post there (its job is cancelled) |
| POST | `/api/targets/{id}/retry` | | `{"target", "message"}`: failed/skipped → queued again |
| GET | `/api/browser` | | `{"browser": BrowserStatus}` |
| POST | `/api/browser/open` | `{"url"?: str}` | `{"browser", "message"}`: shows the shared browser on the Mac (default: a blank Google page) so Joe can log in to anything |

**BrowserStatus**: `{"running": bool, "visible": bool, "open_tabs": int, "login_tabs": ["meetup", …],
"profile_saved": bool, "busy_job_id": int|null}`. `GET /api/accounts` also returns `"browser": BrowserStatus`.
`POST /api/accounts/{site}/login-window` now opens that site's login page as a tab in the shared browser.


## Event types

**EventType**
```json
{"key": "comedy", "name": "Comedy", "email": "info@…", "imap_host": "imap.gmail.com", "imap_port": 993,
 "imap_username": "", "has_imap_password": true, "imap_password_from": "own|email_account|",
 "facebook_page": "…", "linkedin_page": "…",
 "tag_handles": "…", "audience": "…", "enabled": true, "logins": [Account],
 "last_test_at": "…|null", "last_test_ok": true|null, "last_test_message": "…", "updated_at": "…"}
```
**Account** also has `"event_type"` (a type key, or `""` = shared by every type) and `"event_type_name"`.
**JobDetail** also has `"event_type": {"key", "name"}|null`. **BrowserStatus** also has `"mode": "chrome"` and
`"offline": str|null` (why Joe's Chrome can't be used right now).

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/event-types` | | `{"event_types": [EventType], "shared_logins": [Account]}` |
| POST | `/api/event-types` | `{"key"?, "name"?, "email"?, "imap_host"?, "imap_port"?, "imap_username"?, "imap_password"? ("" keeps it), "facebook_page"?, "linkedin_page"?, "tag_handles"?, "audience"?, "enabled"?}` | `{"event_type", "message"}` (no key = new) |
| POST | `/api/event-types/{key}/delete` | | `{"message"}`; also removes that type's own logins and passwords |
| POST | `/api/event-types/{key}/test-email` | | `{"ok", "message", "event_type"}` (logs in to IMAP, reads nothing) |
| POST | `/api/accounts` | also `"event_type"?: str` | a new login for a type gets a site key like `eventbrite-comedy` |


## Affiliate links

Settings for this feature are in `config/affiliate.json` (every key required; a missing or unknown key is an
error naming the file).

**AffiliateMailbox** (the inbox affiliate sign-ups use; read over IMAP only, it has no sending details)
```json
{"address": "…", "imap_host": "…", "imap_port": 993|null, "imap_username": "", "has_password": true}
```
The password is kept in the Keychain (`affiliate:imap`) and is never returned.

An **Account** with `"event_type": "affiliate"` (`"event_type_name": "Affiliate"`) is a login for affiliate jobs:
they use those and the shared ones, never an event type's, and no other job uses them. `POST /api/accounts`
accepts `"event_type": "affiliate"`. No event type can have the key `affiliate`.

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/affiliate/mailbox` | | `{"mailbox": AffiliateMailbox}` |
| POST | `/api/affiliate/mailbox` | `{"address", "imap_host", "imap_port", "imap_username"?, "password"? ("" keeps it)}` | `{"mailbox": AffiliateMailbox}`; 400 with `detail` when the address or port is wrong |
| POST | `/api/affiliate/mailbox/test` | | `{"ok", "message", "mailbox"}` (logs in to IMAP, reads nothing) |
| GET | `/api/affiliate/links` | | `{"links": [AffiliateLink], "frequencies": [str]}` (the "how often" choices, in the settings file's order) |
| GET | `/api/affiliate/links/{id}` | | the link's notebook, below; 404 for an unknown id |
| POST | `/api/affiliate/links/{id}` | `{"status"?: "active" \| "paused", "how_often"?: str}` | `{"link": AffiliateLink}`; 400 with `detail` for an unknown "how often", an empty body, or an ended link (queue it again from New task instead); 422 for any other `status` |

**AffiliateLink**
```json
{"id": 1, "link": "https://…", "programme": "", "about": "", "my_experience": "", "how_often": "every day",
 "profiles": ["channel id"], "status": "active|paused|ended", "status_reason": "",
 "last_run": "ISO time|null", "next_run": "ISO time|null", "referrals": 3, "paid_referrals": 1,
 "posts": 4, "listings": 1}
```
`programme` is empty until the first run names it. `referrals` and `paid_referrals` are the latest counts read
from the programme's dashboard (null when not known). `posts` counts posts scheduled or published; `listings`
counts live listings on outside sites. A link appears once its first task has started.

**The notebook** (`GET /api/affiliate/links/{id}`)
```json
{"link": AffiliateLink,
 "brief": {"programme": "", "offer": "", "who_qualifies": "", "new_person_gets": "", "joe_gets": "", "bans": "",
           "public_sharing_allowed": true, "dashboard_url": "", "terms_url": ""} ,
 "notes": [{"kind": "learned|ideas|next|notice", "text": "", "created_at": "ISO time", "job_id": 12}],
 "actions": [{"id": 1, "kind": "post|listing", "where": "Threads: joe", "angle": "", "format": "", "tone": "",
              "text": "", "link_in": "post|first_comment|", "scheduled_for": "YYYY-MM-DD|null",
              "status": "scheduled|published|failed|dropped|posted|already_listed|skipped|needs_you",
              "note": "", "result_url": "", "metrics": [{"views": 120, "likes": 4}], "created_at": "ISO time",
              "job_id": 12}],
 "results": [{"day": "YYYY-MM-DD", "referrals": 3, "paid_referrals": 1}],
 "places": [{"name": "", "url": "https://…", "rules": "", "has_account": false, "last_used": "ISO time|null"}]}
```
`brief` is null until the first run has written it. Notes and actions are oldest first. `where` is the profile's
name ("Network: name"; its channel id when the Social Engine can't be reached) or the outside site's name.
`metrics` is null until the Social Engine has numbers for the post, then one row of numbers per place the post
went to. A post counts for its `scheduled_for` day in every status except `dropped` (the engine refused it or
was never asked); `scheduled` with a note that the engine gave no answer means it isn't known whether it went
out. `scheduled_for` follows the engine's own day for the post at each run. `places` are the outside sites known to every link. `job_id` is the run (a `promote_link` task).

Tasks: a `promote_link` task is one run for a link; `GET /api/jobs/{id}` gives it a `promotion` like an event
promotion's (`event` is null; `targets` holds its outside site, with the same `need`, Done, Skip and Retry). Its
`promote_link_post` child task lists the link on that site. A run the worker queued itself has
`created_by: "affiliate-schedule"`.
