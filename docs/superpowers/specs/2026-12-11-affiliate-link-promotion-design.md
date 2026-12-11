# Affiliate link promotion in the Task Agent

Status: Joe said to build it (2026-12-11). Plan: `docs/superpowers/plans/2026-12-11-affiliate-link-promotion.md`.

## Why

Joe belongs to many programmes that pay cash when someone signs up through his referral link. Sharing them by
hand doesn't happen. He wants the Task Agent to take a link, work on it on a schedule, find fresh ways to
promote it, remember what it has done, and put it out in whatever tone gets people to use it.

## Goals

- A built-in template **Promote an affiliate link**. Fields: the link, "About it" (optional), "My experience"
  (optional), how often (every day, every other day, every week), which of Joe's personal profiles to post to.
- It repeats on its own until Joe pauses it.
- A notebook per link in the Task Agent's own SQLite database. Every run reads it first and adds to it last,
  so a run carries on from the one before.
- The agent can use: Joe's Chrome, Brave search, page fetch, Postiz (through the Social Engine), Grok for text,
  Grok for images, its own mailbox (read only), saved logins, and "ask Joe".
- It posts without approval.
- A ceiling: one affiliate post per profile per day across all links. Links take turns.
- It learns from results: post numbers from Postiz and referral counts from each programme's dashboard.

## Non-goals (this round)

- Paid ads, video, link shorteners, click tracking.
- Posting in other people's groups, subreddits, comment threads or private messages.
- Bio Luxe Lab's and RevenueMind's channels.
- A "Joe's picks" page for the Instagram bio link (later; until then Instagram is off by default).
- Sending email of any kind.

## What would make it a failure even if it works

- A spam flag or ban on one of Joe's personal accounts.
- Made-up earnings, or first-person claims Joe never made.
- An affiliate post without an ad label.
- Signing up through one of Joe's own links (programmes treat this as fraud).
- Several ads a day on one profile.

## How it works

### A link and its schedule

A new table holds one row per link: the link, the programme's name, "About it", "My experience", how often,
the ticked profiles, status (active, paused, ended), the brief, last run and next run. Queuing a task from the
template creates the row and the first run. The same link queued again updates the existing row.

The worker already has a scheduler. A new check on it queues a run for every active link whose next run is due.
Each run carries a key made from the link and the date, so a restart never queues it twice. When several links
are due, the one that has waited longest goes first.

The Task Agent page in the admin app gets an **Affiliate links** list: each link, how often, last and next run,
sign-ups if known, pause and resume, change how often, and the notebook to read.

### One run

A run is a planning job (new task type `promote_link`), shaped like the event-promotion planner.

1. **Code prepares the first prompt** before the model starts: the brief, the notebook, numbers for earlier
   posts, sign-up counts so far, which ticked profiles are still free today, and the outside places already
   known. It also fetches the link; a link that no longer loads ends the run.
2. **First run only:** the agent reads the offer page and the referral terms and writes the brief: what the
   offer is, who qualifies, what the new person gets, what Joe gets and when, what the programme bans, and
   where referral counts are shown.
3. **Results:** if the brief names a dashboard and Chrome is logged in there, the agent reads the referral
   count. If Chrome isn't logged in, it notes that and carries on; it asks Joe once, not every run.
4. **Research:** Brave search, Grok and pages in Chrome: how others promote this programme, new angles and
   formats, and outside sites that welcome referral links.
5. **The plan** is the job's result: posts for the profiles it judges right for this offer (not every ticked
   profile every time), at most one outside place, and its notes: what it learned and what it intends next.
   Each post has an angle, a format, a tone, the text, where the link goes (in the post or in the first
   comment) and, if it wants a picture, a description of it.
6. **Code acts on the plan:** it checks each post, sends the profile posts to the Social Engine, queues a
   posting job for the outside place, writes the notebook, and sets the next run.

If the agent judges the offer has ended, the link's status becomes "ended", nothing is posted, and Joe gets a
Telegram message.

### Posts on Joe's profiles

No model is needed for this step. Code sends each post to the Social Engine for the Joe Bains brand: the text,
the profile, the first comment if the link goes there, and the picture description. The engine owns Postiz
already (both servers, caption limits, post numbers), so the Task Agent never talks to Postiz itself.

- Code, not the model, makes sure every post carries the link and the ad label, and fits the profile's length
  limit. A post that fails is dropped and noted.
- The picture is made by the brand's image model on the Models page (Grok). One picture per post at most.
- Posts go out at a sensible time for that profile, using the posting times the engine keeps per channel, not
  the minute the job ran.

### Outside places

One posting job per place (a sibling of the event `promote_post` job), in Joe's Chrome. It reuses the existing
page tools, saved logins, inbox check, "save new login" and "ask Joe".

- The agent only uses a site whose own rules allow referral links. It reads the rules first and the place's
  row records what they say. Referral-code directories are the main target.
- A place is signed up to once and then serves every link. One live listing per link per place: update it,
  don't repost.
- At most one new sign-up per run (a setting).
- Sign-ups use Joe's real name and the agent's mailbox. The agent never invents details.
- It never opens any of Joe's affiliate links to sign up itself.
- It stops and asks Joe on Telegram for a phone code, a payment, ID, or a check it can't pass.

### The agent's mailbox

Settings gets an **Affiliate mailbox**: address, IMAP host, port and password (password to the Keychain, as
with the other mailboxes). It has no sending details at all, so it cannot send. The address is not written in
this repo. The inbox check gives the agent only codes and verification links from the site it is signing up
to, as it does for events today. Logins the agent creates are filed as affiliate logins, so event jobs don't
use them and affiliate jobs don't use the event ones.

### The notebook

Tables in the Task Agent database:

- **Notes:** per link and run: the brief, what was learned, ideas, what it intends next.
- **Actions:** every post and listing: link, run, profile or place, angle, format, tone, text, where it went,
  when, status, and its numbers once known.
- **Results:** per link and date: referrals and paid referrals read from the dashboard.
- **Places:** each outside site: address, what its rules say, whether we have an account, last used.

The agent writes notes only through its result, so they are checked before they are stored. The prompt gets
the brief, every "learned" note, the last run's intentions and the most recent actions, cut to a size that
fits the model's 64K window (the size is a setting).

### Learning

Before each run, code asks the Social Engine for the numbers on earlier posts and stores them with the action.
The prompt shows them next to the angle, format and profile, with sign-ups over time. The agent is told to
lean on what worked, always keep one new idea running, and never reuse a text.

### The ceiling

A setting, one affiliate post per profile per local day, counted from the actions table. A link whose ticked
profiles are all taken today moves to tomorrow and goes ahead of the links that posted today. So "how often"
is the most often a link goes out, not a promise.

### Honesty rules (fixed, not left to tone)

- Every post has the ad label. The label per platform is a setting.
- First-person claims come only from "My experience". Everything else comes from the offer page.
- No income promises beyond what the offer page states.

### Monday review

The Task Agent's weekly Telegram review gets an affiliate section: per link, what went out, the best post,
sign-ups this week, and anything paused, ended or waiting for Joe.

### Grok

The planner gets an `ask_grok` tool for angles, what's being talked about, and sharper copy. Like pictures, it
goes through the Social Engine, which holds the key on the Models page. The Task Agent never holds the key.

## Setup Joe has to do

1. **Move the personal profiles into the "Joe Bains" group in Postiz**, except Threads, which stays with the
   shop. That group is empty today. The personal LinkedIn and Reddit profiles sit in the shop's group (both
   switched off there), and the personal Instagram and Tumblr sit in RevenueMind's. A brand only sees its own
   group, so the agent can't post to a profile until it moves. Until then the agent researches and uses
   outside sites only.
2. ~~Enter the affiliate mailbox on the Settings page.~~ Not Joe's job any more: the mailbox's IMAP token is
   in `docs/emails.md` (git-ignored, never printed or committed). The builder saves it through the Settings
   page's own save path during setup, so it lands in the Keychain like the other mailbox passwords.
3. ~~Add the Grok models to the Joe Bains store.~~ Not needed: the brand file borrows the shop's.

## Approaches

- **A. Copy the event-promotion shape (chosen).** A planning job per run, then one small job per place.
  Reuses the inbox, saved logins, "ask Joe", retries and the needs-you flow. One failed sign-up doesn't sink
  the run. New: the repeat schedule, the notebook tables, the ceiling, and the engine calls.
- **B. One big job per run.** Less code, but the local model loses the thread on long mixed jobs, and one
  stuck form loses the whole run.
- **C. Postiz half as a Social Autopilot campaign.** Slots and ceilings come free, but the feature and its
  notebook split across two systems and two databases.

Joe picked A.

## Calls made while writing this (Joe hasn't seen these one by one)

- The agent describes a picture and the engine makes it; the agent doesn't make or look at the image itself.
- Notes are written through the job's result, not a tool during the run. A crashed run loses its notes.
- The same link queued twice updates the first one.
- A link with no free profile today moves to tomorrow rather than posting late in the day.
- Instagram is offered but unticked by default (a setting). Reddit is not offered: see below.
- The shop's Bluesky account is not offered: it is the shop's, not Joe's.
- Outside places post without approval, within the rules above.

## Settled after the builder check (2026-12-11)

A fresh engineer read this design and listed what they would have had to guess. The answers:

1. **What enforces the honesty rules.** Code adds the link and the ad label itself, so no post can go out
   without them. Code also rejects a post when a money figure or percentage in it appears nowhere in the offer
   page, the programme's terms page, "About it" or "My experience", and when it claims in the first person to
   have earned or been paid while "My experience" is empty. The rest (tone, the programme's bans) is in the
   prompt on every run. If the terms don't allow sharing the link in public, the link is paused, nothing is
   posted and Joe gets a Telegram message.
2. **Programmes on the browser's never-open list** (banks and payment sites). The list stays as it is. The agent
   reads such an offer page by plain fetch, never opens it in Chrome, and so has no referral counts for it.
   The example link for the first watched run is the Respondent one Joe gave.
3. **The brand's own daily post.** An affiliate post sits beside it: it takes none of the brand's daily slots
   and the brand's post takes none of the affiliate ceiling. So a profile can carry the daily post and one ad
   on the same day. The affiliate post still keeps the usual gap from other posts on that profile.
4. **Profiles with no post numbers.** Postiz gives numbers for Threads and Instagram only. For LinkedIn and
   Tumblr the agent learns from sign-ups alone. Reading numbers in Chrome is not built.
5. **Reddit** is not offered. The engine can only post into a subreddit, and subreddits are a non-goal.
6. **`ask_grok`** is for angles and sharper copy. It has no live search; Brave search covers what's current.

Also settled while planning the build:

- A link needs no profile. With none ticked it still researches and uses outside places.
- Runs start at a set morning hour, so their posts land the same day. A run that fails or is skipped tries
  again the next morning.
- The Joe Bains brand borrows the shop's Models page for Grok (named in the brand file), so Joe adds no models.
- The agent's settings are in `task-agent/config/affiliate.json`.
- Joe decided (2026-12-11) that the Threads profile stays in the shop's Postiz group, where the shop posts to
  it. It is not moved to "Joe Bains", so the agent does not post to Threads.

## Left to the builder

- Whether the outside-place job is a new task type or the event one made general. Either way the page tools,
  login tools and needs-you flow are shared, not copied, and the existing "needs you" page, Telegram prompts
  and Done button keep working.
- The exact Social Engine routes: one to publish ready-made text (with optional first comment and picture
  description) to named channels of a brand, one to ask the brand's text model. Reuse the existing publisher
  and the existing post numbers; add nothing Postiz-specific to the Task Agent.
- Whether the Models page can hold models for a brand with no Shopify shop. If it can't, the brand file names
  the store whose models it borrows.
- The two new field kinds on the New task page: a single choice (how often) and ticks (profiles).
- Table and column names, and how the mailbox reader is shared with event types.
- Every number here (ceiling, sign-ups per run, prompt size, ad labels) is a setting, never a value in code.
- Tests must not publish. The first live run is watched, on the example link.
