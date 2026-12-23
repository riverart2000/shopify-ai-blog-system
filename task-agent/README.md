# Task Agent

Background agents that do web, email and promotion work, **one job at a time**, on the local
model set in `~/.config/local-ai` (the same one the Social Engine uses,
with thinking turned on for agent work). Spec: `../TASK-AGENT.md`.

## Status
- **Done:** job queue (SQLite), worker, audit log, crash-safe resume, cancel/pause, `research` task,
  task templates, the **Task Agent** page in the Shopify admin app (tasks, templates,
  settings, email account, site logins), Telegram, and **event promotion** in one shared browser.
- Next: C email, D triggers from other systems (planned for n8n, which was removed on 5 Nov 2026).

## Admin page
Shopify admin → **Task Agent**. The app talks to the worker's private API on `127.0.0.1:4100`
(contract: `API.md`) with `TASK_AGENT_API_KEY`, which must be the same in `task-agent/.env` and the
live release `.env`. Passwords typed on the page go to the macOS Keychain (service `task-agent`).

## The browser: the agent's own
Agents work in **their own Chrome profile** (`profiles/shared/`, never committed; `task_agent/browser.py`), so Joe's
Chrome doesn't have to be open. Sites Joe must log in to once (Facebook, LinkedIn) are opened from the Logins page.
Setting `BROWSER=chrome` uses Joe's everyday Chrome instead, through the OpenClaw
extension (`task_agent/chrome.py`: each action is one `openclaw browser --browser-profile chrome --json …`
command, about 4 seconds; typed text goes in on stdin, never on the command line). Agents open and close only
their own tabs. If Chrome or the extension isn't connected, the task hands itself to Joe (Telegram card) instead
of failing.
Code, not the model, types passwords (from the Keychain); the model can't type into password or payment boxes.

## Event types
Joe runs several kinds of events (seeded: Comedy, Bloomsbury speakers, Biohacking, Juggling; edit them on the
Settings page). Each type has its own email (with IMAP, so the agent can read sign-up codes), its own Eventbrite
and Meetup logins (logins tagged with the type) and its own Facebook Page and LinkedIn Page. Facebook and
LinkedIn themselves are one shared personal login (logins with no type). A promotion task picks a type, and the
agent then sees only that type's logins plus the shared ones. One Chrome can only be logged in to one Eventbrite
or Meetup account at a time, so the agent checks whose account it's on and switches with the type's saved login.
`check_inbox` returns only codes and the site's own verify/login links from the last 30 minutes, never whole
emails. The IMAP password is in the Keychain (`event-type:<key>:imap`); a type whose inbox is the same mailbox
as Settings → Email account uses that account's saved password instead, so it's stored once.
IMAP and SMTP check certificates against the Mac's own trust store (`tls.py`): Python's built-in list on macOS
is missing newer roots such as Let's Encrypt's ISRG Root X2.

Web search uses **Brave Search** when `BRAVE_API_KEY` is in `.env` (or `brave:api_key` in the Keychain), with
DuckDuckGo and Bing as backups.

## Promote an event (template `promote-event`)
1. `promote_event` reads the event pages (their schema.org data first; code keeps the event's picture from them,
   since the model often leaves it out of its plan), then plans up to 15 places:
   listing sites (only for our own events), Facebook groups (starting with the ones Joe is in) and
   forums. Every place must have come up in a search or page, or the plan is sent back.
2. Each place becomes a `promote_post` job (`parent_id` = the promotion; hidden in the task list).
   Listing sites go first. Facebook groups are paced: at most 5 a day per event, a random 30-60 minutes apart
   (after any group post already planned), 09:00–21:00, never in the last 2 hours before the event.
3. The event type's own Facebook Page and LinkedIn Page become places too (posted as the Page, in Chrome).
   Social Autopilot is only for Bio Luxe Lab, so promotions never post through it.
   Places can also be **outreach**: organisations whose people would come (offices, societies, hotels, newsletters…).
   The agent finds its own angles and sends each one personal email, once ever per address, only to a published
   contact address, with a line on how to opt out.
4. A promotion never waits for Joe. When a listing site needs a person (captcha, text code, phone number), the
   agent emails the site from the event type's address instead (`email_site`: one email per place, only to an
   address shown on the open page), or leaves the place out with the reason. Other task types still hand over.
5. A posted result must be an address the browser really opened. Telegram gets the plan and one
   final report. **Edit** on a task that hasn't started (queued, failed or cancelled) changes its
   details and queues it again under the same number. **Clone** on any task copies its values into
   a new one; cloning a promotion reuses the places that worked and still looks for new ones.
   When a site writes back, the worker (`tasks/replies.py`, every `REPLY_CHECK_MINUTES`, default 15) queues an
   `answer_email` job: it replies if needed (at most 3 per site), and Joe gets a line on Telegram.
6. **Event feeds** (`config/event-feeds.json`, `event_feeds.py`): once a day after 09:00 London the worker reads
   Joe's Luma profile (Luma's public profile API) and Meetup group (the page's own event data) and queues a
   promotion for each upcoming show within 60 days that has none yet. The same show on both pages (same event
   type and start) is one promotion with both links plus the feed's `always_include` links; it starts 12 days
   before the show. Any show whose own link is in a promotion already (done, queued or cancelled) is left alone.

## Run again, pin and daily
Any task started from a template has **Run again** once it's done (a fresh copy; the old one keeps its result), **Edit**
(on a finished task it changes the next run only), **Pin** (stays at the top of the Tasks page) and, on its own page,
**Run daily at**. The worker checks every minute (`check_daily_tasks`): one copy a day, late if the Mac was off, never while
the last copy is still going. A daily run that can't start shows as a failed task, so Telegram reports it.

## Sync events (template `sync-events`)
Copies the upcoming events on one page to Joe's other event pages. The form has two boxes: **where to get the events**
(one link) and **where to sync them to** (one link per line). They start with the pages in `config/event-sync.json`; the
shop's Shopify settings are there too. The source has to publish its event data: OpenComedy, Eventbrite and a Meetup
group's main page do, a Luma profile doesn't.

1. Code (`event_sync.py`) reads the source page in Joe's Chrome (it refuses plain web readers) and compares it by start time
   with Eventbrite, Meetup and Luma's public pages. If the source can't be read, the task fails and changes nothing.
   `monthly_limits` holds how many shows a month a site's plan allows (Meetup: 2). Shows over that are left off, latest
   first, and noted in the result; that isn't a problem, so Telegram stays quiet.
2. Code adds a ticket for each missing date to the shop product through the Shopify Admin API, with the last ticket's
   price and `tickets_per_show` places. A ticket with the right date but another time is reported, not changed.
3. The agent (`tasks/sync.py`) checks Facebook and LinkedIn, which only show their events when logged in, and adds the
   missing shows, copying an earlier show where the site can. It always uses **Joe's everyday Chrome** (`joes_chrome`),
   whatever `BROWSER` says. A site that is logged out is reported as `needs_login`: log in there and run it again.

Joe gets a Telegram message, with a Try again button, when a page is logged out or failed, a ticket's time is wrong,
or the whole task failed. A sync with nothing wrong sends nothing.

Nothing is ever changed or deleted, so a cancelled show has to be taken down by hand. Prices aren't compared.

## Affiliate links (template `promote-affiliate-link`)
Give it one of your referral links (the ones that pay you when someone signs up). It keeps promoting that link
on a schedule until you pause it, and keeps a notebook per link so each run carries on from the last.

1. **Queue it** from New task → Promote an affiliate link: the link (https only), "About it", "My experience",
   how often, and which of your own profiles to post to (tick boxes; none ticked is fine: it then only uses
   outside sites). The same link queued again updates the one that is there and makes it active again.
2. **A run** (`promote_link`) first reads the link's page by plain fetch (never in Chrome). If the page doesn't
   load, the run stops and tries again tomorrow. It then researches (web search, pages, Grok through the Social
   Engine) and returns a plan: posts for the profiles that are free today, at most one outside site, and its
   notes. The first run also writes the brief (what the offer is, what the terms forbid, where sign-ups show).
3. **Code checks the plan** before anything goes out, and sends it back to be fixed if: a profile isn't free
   today, the text is too long once the ad label and the link are added, an amount (money, a percentage, "5k",
   "2x", in digits or in words) isn't on the offer page, the terms page, in "About it" or in "My experience",
   it says you earned or were paid ("I earned", "Made $50", "my first payout", "paid me") while "My experience"
   is empty, the text was used before, or the outside site never came up in its searches. The picture's
   description is checked for amounts and earnings claims too. Code, not the model, adds the link (unchanged:
   no short link, no tracking) and the ad label: a label the model wrote is taken out and code's own goes in.
4. **Posts** go to the Social Engine as ready-made posts for the brand in the settings file; the engine picks
   the time. Only a post the engine refused (or was never asked for: engine down before the run, no time left
   today and tomorrow) is recorded as dropped with the reason. When the engine gives no answer (a timeout, an
   error of its own) it is asked once more; if there is still no answer the post stays counted for its day, with
   a note saying it isn't known whether it went out. A post the engine reports as failed keeps its day too (the
   engine may try it again), and each run copies the engine's current day for a post into the notebook. A run
   the engine took nothing from, or that found none of the link's profiles free, is tried again tomorrow. A
   link you pause (or that ends) while its run is working posts nothing and queues no outside site.
5. **The outside site** becomes a `promote_link_post` job in your Chrome (hidden in the task list, like an
   event's places). It reads the site's rules first, keeps one listing per link per site, signs up only with the
   name in the settings file and the affiliate mailbox, and never opens any of your referral links, however the
   address is spelled (the list is read from the notebook at each check). On a page of a site one of your links
   is on, it can read and click but not type, tick, choose, press keys, upload or use a login. A job whose link
   was paused or ended before it started is cancelled. When it needs you (phone code, payment, ID) you get the
   same Telegram card and Done button as for events.
6. **If the offer has ended**, or its terms don't allow sharing the link in public, the link is ended or paused,
   nothing is posted, and you get a Telegram message. The Monday review has an affiliate section.

- **Settings:** `config/affiliate.json`. Every key is required and nothing has a built-in value: the brand whose
  profiles are used, the "how often" choices and which one a new link starts on, the morning hour runs start,
  how often the worker looks for due links, the ceiling, sign-ups per run, how much of the notebook goes in the
  prompt, the ad label per network, networks never offered or left unticked, step and time limits, which post
  numbers to keep, the name used for sign-ups, and how far back and how many emails `check_inbox` reads in the
  affiliate mailbox. A broken file stops affiliate runs (the log says what to fix) but nothing else. If it was
  broken when the worker started, restart the worker after fixing it: how often to look for due links is one
  of its settings.
- **The ceiling:** `ceiling_per_profile_per_day` affiliate posts on one profile in one day, all links together.
  Every post counts for its day except one recorded as dropped.
  A link whose ticked profiles are all taken today moves to tomorrow and goes first then, so "how often" is the
  most often a link goes out, not a promise.
- **The mailbox:** Settings → Affiliate mailbox. Read only (IMAP); it has no sending details. The agent gets only
  codes and verification links from the site it is signing up to. Its password is in the Keychain. Logins the
  agent makes are filed as "Affiliate", apart from the event types' logins.
- **Pause, resume, how often:** the Affiliate links page in the admin app (or `POST /api/affiliate/links/{id}`).
  Pausing the whole worker also stops runs from starting. An ended link starts again when you queue it again.

## Inbox assistant (hourly)

Reads Joe's mailboxes with the local model. Settings, mailboxes and the only facts it may state: `config/inbox.json`
(restart after changing it). Code: `task_agent/inbox.py`, cards: `telegram/inbox.py`, tables `inbox_messages` and
`inbox_checks`.

- **By itself:** moves junk to the Junk folder (never deletes), and sends simple answers, requests for missing details and
  booking links, signed as Joe's AI assistant.
- **On Telegram (shop bot):** everything else gets a card with a draft (Send / Ignore; reply to the card to rewrite it).
  Answering from a normal mail app closes the card at the next check. The morning summary lists what was sent and junked.
- **Code, not the model, holds a reply back** (`Inbox._hold_back`, `reply_problems`): unverified sender (DMARC), different
  Reply-To, bulk or automatic mail, an answer to an unknown email, Joe already in the conversation, the per-person and
  daily limits, or money, unknown links or unknown numbers in the text. A second model check reads what is left.
- Emails from before `auto_reply_from` are only drafted. Pausing the worker pauses this too; `"enabled": false` stops it.
- `info@revenuemindproai.com` is left out on purpose: the recruitment engine answers it.
- Passwords are in the Keychain (`inbox:<address>`): `uv run task-agent inbox-passwords`, JSON on stdin.

## Mentions engine (`find_mentions`, daily)

Gets other sites to mention Bio Luxe Lab. Design: `docs/superpowers/specs/2026-12-17-mentions-and-deal-sites-design.md`.
Settings: `config/mentions.json` (every key required). Code: `task_agent/mentions.py` (settings, notebook tables
`mention_pitches` / `mention_blocked` / `mention_seen`, the info@ mailbox), `tasks/mentions.py` (the daily run),
`telegram/mentions.py` (cards). The Social Engine side is `routes/social_engine/mentions.py` (catalogue with £/$
prices, the shop's claim check, backlinks to SEO Growth, visits by UTM).

- **Daily, after `run_hour`** (Europe/London), the worker queues one `find_mentions` job (key `mentions:<date>`), but
  only once the info@ password is saved. Save and test it with `uv run task-agent mentions-mailbox` (prompts; never
  shows it). The command lists the folders; put the Sent folder's exact name in `sender.sent_folder`.
- **Requests in:** HARO and SourceBottle digests that reach info@ (Joe signs up in person — HARO's terms don't
  allow bots on accounts; the agent only reads the emails), and `#journorequest` / `#prrequest` on Bluesky's public
  search (read only; never posts). Not X: its rules ban scripting the site. Guides: Brave search for UK and US
  gift guides and "best X" roundups that publish a contact for suggestions.
- **Pitches:** up to `pitches_per_day`, each 1–3 products. Code checks every pitch (the products and prices are
  real for that market, no made-up percent or review figures, no links in the text, the shop's claim check, the
  address is on the page or in the request, not a blocked address or a place written to in `place_gap_days`) and
  adds the tracked links (`utm_source=<site>&utm_medium=pitch`), the signature and the opt-out line.
- **Joe decides every email** on Telegram: **Send** emails it from info@ (copy in Sent), **Skip**, or reply to the card
  with new text (checked again, then a new card). Cards for services that take answers on their own page say where
  to paste and have **Done** instead of Send. Unanswered cards expire after `card_days`. One follow-up after
  `follow_up_days`, also by card. Replies come as a Telegram note with a suggested answer; Joe answers from info@.
  "Not interested"/"unsubscribe" blocks that address for good. Sent pitches show as `contacted` on SEO Growth.
- **Weekly review** gets one line: pitches sent, replies, live, and visits from pitches and coupon sites.

The standing coupon-site code is **BIOLUXE20** (20% off everything, until 17 Dec 2027). RetailMeNot, CouponFollow and
SimplyCodes only take codes for stores already in their lists, and Bio Luxe Lab isn't, so it wasn't submitted: see
the design's Part 1.

## Commands
```bash
cd task-agent
cp .env.example .env                      # defaults work as-is for oMLX on this Mac
uv run task-agent research "question"     # queue a research job
uv run task-agent run-once                # run ready jobs now
uv run task-agent worker                  # run forever (one job at a time)
uv run task-agent jobs                    # list jobs
uv run task-agent show 1                  # steps + result for job 1
uv run task-agent picture 5 <address|file> # give promotion 5 its event picture (unfinished posts get it)
uv run task-agent mentions-mailbox         # save + test the info@ password the mentions engine sends from
uv run pytest                             # offline tests (fake model, no internet)
```

## Run as a service (24/7, restarts on crash or reboot)
```bash
cp deploy/com.joebains.task-agent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.joebains.task-agent.plist
launchctl print gui/$(id -u)/com.joebains.task-agent | grep state   # → running
tail -f logs/worker.log
# stop:    launchctl bootout gui/$(id -u)/com.joebains.task-agent
```
A stop or restart mid-job is safe: the job goes back in the queue and resumes from its last step.

## Telegram
Approve, ask and instruct from your phone. Set the bot token and your username on the **Settings** page,
then send `/start` to the bot. Only that account can use it, locked to its permanent Telegram id on the first
message. The bot runs inside the worker and long-polls Telegram, so no public address is needed.
- **Two bots:** the shop bot (@Shopifyjb_bot) and the task bot (@Joebains_task_bot, token in the Keychain
  `telegram:task_bot_token` or `TELEGRAM_TASK_BOT_TOKEN` in `.env`). Once Joe has sent the task bot a message, it
  takes the conversation, task results and failures, "a site needs you" cards and promotion plans and reports; the
  shop bot keeps posts, pitches, summaries and its commands, and points free text to the task bot. Until then the
  shop bot does everything. Same owner for both; each keeps its own polling state (`task:` keys).
- **Sends:** posts waiting for approval (with Approve/Reject buttons), failures, results of tasks
  queued from Telegram, and a summary every morning (`TELEGRAM_SUMMARY_HOUR`, default 08:00).
- **Weekly review:** every Monday, just before the ad shortlist, last week against the week before, read from
  Shopify: the shop's visits → carts → checkouts → sales, orders and takings, and where visits came from (paid ads,
  autopilot posts, everything else). A change is only called when it's bigger than ordinary week-to-week ups and
  downs. It ends with up to three actions, closest to money first: the checkout, products to feature, the paid ads
  (which shortlisted video sold, or that the ads ran without the shortlist link), a product page with visits but no
  carts. "Feature these products" comes with Confirm: Social Autopilot's planning then leads with them for a week
  (`review.focus_days`). The rest are yours to do. Channels are never proposed for switching off. `/review` sends
  it now. The thresholds are Social Autopilot settings (`review`); the code is
  `services/social_engine/analytics/weekly.py`.
- **Weekly ad shortlist:** every Monday (`TELEGRAM_ADS_WEEKDAY`, 0 = Monday) from the summary hour, the most-watched
  videos of the last two weeks that haven't been sent before, each with its file, ad text and a link tagged
  `utm_medium=paid` and the post's id, ready to run in Meta Ads Manager. `/ads` sends the next ones now. How many,
  the window and the link's tags are Social Autopilot settings (`ads`). What each shortlisted video brought as an
  ad (visits, carts, sales by its post id) goes back into planning, so new videos reuse the angles that sold.
- **Answers:** questions from live Social Autopilot and Task Agent data, using the shared local model.
- **Changes:** pause/resume campaigns, approve/reject posts, auto promotions on/off, queue/cancel/retry tasks.
  The model only *proposes*; each change runs (by code, not the model) after you press Confirm.
- Needs `SOCIAL_API_KEY` in `.env` (the live server's `AI_BLOG_BACKEND_API_KEY`).

## Model
**The model is set in one file: `~/.config/local-ai/model.json`** (server, text model, vision model, context window,
answer cap), read by OpenClaw, the Task Agent and Social Autopilot alike, because two large models can't fit in
memory together. No code names a model: `.env` and the admin page can't override the file, and if it's missing or
incomplete the Task Agent stops with a message naming the file and the problem (`task_agent/local_model.py`;
Social Autopilot instead switches to its fallback model and its AI check says why). Without a `vision_model`,
images go to the text model.

To change models, run `local-llm use <name>` (`local-llm list` shows the saved ones). It updates oMLX, `model.json`,
OpenClaw and the Task Agent; Social Autopilot reads the new file by itself. `model.json` is generated, so don't edit it.

One model does text and images, because two large ones don't fit in memory. Since 22 Dec 2026 it's Mistral 5 Nano 95B,
in its own runtime that oMLX forwards to. It always thinks a little, even when asked not to. The Task Agent asks for
thinking; Social Autopilot asks for none and adds `ai.thinking_tokens` to each reply limit so the answer isn't cut off.

## How a job runs
1. A job is queued in `data/task_agent.db` (a repeated `--key` never creates a second job).
2. The worker claims it and builds that task type's agent. The agent sees **only that task's tools**.
3. Before every model call, the conversation so far is saved. If the worker or oMLX dies mid-job,
   the job goes back in the queue and **resumes** without redoing finished steps.
4. Every tool call is logged to `agent_steps` and `logs/<job_id>/steps.jsonl`; the result goes to
   `logs/<job_id>/result.json`.
5. Limits: 60 model calls / 20 minutes per job (a task type can set its own: posting one event in one place is
   150 / 60 min). Every request tells the agent how many steps it has left, and in the last 6 to stop and
   return what it has, so a long search ends with a result rather than a budget failure. Model-server or network errors retry with backoff (3 attempts); anything else fails with the
   error recorded.
6. A failed page action tells the agent OpenClaw's own error and shows the page as it is now (fresh refs). The same
   action failing 3 times gets a "do something different" warning; 8 failed page actions in a row stop the job
   ("the last 8 page actions all failed"), so a stuck job doesn't use its whole budget. After a restart the job's
   tab is gone: the agent is told to open the page again, and refs from before the restart are checked first.
7. What the agent sees of a page (`tools/browser.py`):
   - Anything that reacts to a click has a ref, not only links and buttons (menu rows and calendar days are often
     plain elements).
   - An open dialog is shown first. On a page too long for OpenClaw to read in full (Facebook: 40,000 characters),
     only the dialog on top is read and shown, because sites draw dialogs last and it would be cut off.
   - A click on something that's covered says what covers it (a dialog, an open menu's full-page layer, or a
     sticky bar), so the agent deals with that instead of clicking again.

## Guardrails in place
- Web pages and search results are wrapped as `<untrusted_data>`; the rules (sent on every request,
  never trimmable) tell the model it's data, not instructions.
- Fetches to this Mac, the local network or Tailscale are blocked (so a page can't steer the agent
  at oMLX's admin API or the live server). In the browser the same check runs on every page that is shown or
  used, so it also covers where a click, a redirect or a new tab led: the tab goes back and the agent is told
  "[Blocked]".
- Sites agents never use in Joe's Chrome, whatever a page says: email, the Google account pages, the Shopify
  admin, banks and payment sites. The list is `browser_blocked_hosts` in `src/task_agent/config.py`; replace it
  with `BROWSER_BLOCKED_HOSTS` (a JSON list) in `.env`. A host covers its subdomains. Facebook, LinkedIn,
  Eventbrite, Meetup and "Sign in with Google" (accounts.google.com) are not on it.
- A saved login is only typed on its own site (the host of its login page, or a sub- or parent domain), and
  the password only into a password box. If a site logs in on another address, save that address as the login
  page.
- One worker per database (`data/worker.lock`): a second `task-agent worker` or `run-once` stops at once
  instead of running the same job again.
- Research results may only cite pages the agent actually opened, or they're sent back.
- The agent never pays; payment steps go to Joe.
- Browser agents never see passwords (code types them from the Keychain), can't type into card fields,
  and only keep the latest two page views in memory (older ones are trimmed to their address).
