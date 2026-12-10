# Founder video script studio — design

Date: 2026-12-10. Status: draft for approval.

## Why

Joe has a podcast room booked and can record many founder videos in one sitting. He wants Social
Autopilot to suggest creative video ideas and write scripts he records from, with his own thoughts
steering both. Finished videos go to the brand's YouTube channel and then through the existing
Founder Videos pipeline (YouTube link → Postiz cuts clips → clip posts everywhere). Later the same
notes, scripts and recordings feed a free PDF book given away for an email address (a separate,
second project; out of scope here).

## What exists today (do not rebuild)

- Founder Videos page (`app/routes/app.social.founder-videos.tsx`) and API
  (`routes/social_engine/founder.py`, `services/social_engine/founder/`, table
  `social_founder_videos`). A video arrives by drop folder or pasted YouTube link, with an optional
  note and product; the note and title feed the full YouTube post and the clip captions. Never used
  yet (0 videos).
- Postiz clipping cuts `clips_per_video` (5) clips per video, ≈120 source minutes a month on the
  Team plan (`max_source_minutes`).
- Local model: the router's primary provider (`ai/llm.py primary_provider`), today Qwen4 35B named by
  `~/.config/local-ai/model.json`. Models-page text models (`models` table, `model_type='text'`,
  includes `grok-latest`) are callable through `RegistryModelProvider(store_id, model_id)` and are
  already listed by `GET /settings` as `fallback_models`.
- Brand voice and health-claim rules: `ai/prompts.py` (`voice_rules`, `compliance_rules`,
  `products_block`), `ai/guard.py claim_issues`. Founder name/bio in settings.
- Product markets (`markets_json`, 2026-12-10): GB, US or both. ~90% of social visitors are US.
- Background jobs (`db/social_engine/jobs.py enqueue`, `@job(..., lane="llm")`).

## Goals

1. **Ideas from my thoughts.** Joe types free-form thoughts (a theme, a story, an opinion, what
   customers ask), optionally picks products, picks the model and how many ideas; the studio returns
   that many distinct video ideas: title, one-line angle, format (e.g. myth vs fact, day in my
   routine, unboxing, customer questions, founder story, side-by-side), featured products.
2. **Scripts in the style I pick.** For any idea Joe picks a delivery style — word for word, bullet
   points, or mix (default) — and the model; the studio writes the script:
   - short word-for-word intro (≤20 s) and outro for the full YouTube video;
   - `clips_per_video` segments, each a stand-alone 45–90 s clip: hook, body, close. Mix = hook and
     close word for word, body as talking points with prop/demo cues; word for word = body as full
     sentences; bullets = everything as talking points;
   - suggested YouTube title and description (to paste when uploading);
   - total length aimed at `script_minutes` (new setting, default 8) so a month's clipping budget
     fits ≈15 videos.
3. **My input on every script.** "Rewrite with my notes" takes extra thoughts and regenerates (model
   and style can change); Joe can also edit any line by hand and save.
4. **Readable in the room.** A large-print read view per script (hooks/closes bold, big type, works
   on a phone or iPad in the Shopify app) and a print button.
5. **Flows into the system.** When Joe adds a video (YouTube link or drop folder), he can pick the
   script it was recorded from. The video then takes the script's YouTube title as its title, its
   products, and a note built from the idea and segment hooks, so the full post and clip captions
   know what was said. The script is marked recorded.
6. **Health-claim check.** Every generated or edited script runs through `claim_issues`; problems
   show as warnings on the script (not a block — Joe is the one speaking).

## Non-goals

- The PDF book / lead magnet (next project; will reuse these scripts plus transcripts).
- A scrolling teleprompter, recording, editing or transcribing video.
- Ideas or scripts generated on a timer without Joe asking.
- Mapping segments to the exact clips Postiz cuts (Postiz picks the clips).

## Anti-goals

- Health claims, condition names, promised results (the shop's compliance rules apply in full).
- Scripts that read like ads; it should sound like Joe talking.
- A model silently swapped: if the chosen model fails, the script shows the error and a retry, it
  never quietly uses another model.
- Hardcoded model names or lengths in code (settings and the model file own them).

## Approaches considered

1. **Script studio on the Founder Videos page, saved and linked to videos (picked by Joe).** Ideas
   and scripts persist, read view for the room, linked to the videos they become. Largest build.
2. Generate-and-copy form, nothing stored. Small, but the list is lost mid-session and nothing links
   videos back to scripts.
3. No build: write a batch by hand. Fast, no model choice, not repeatable. Being done once now as a
   stopgap while 1 is built (a large-print PDF batch of 8 scripts).

## Decisions

- **Storage:** new table `social_founder_scripts` (migration v8): id, store_id, status
  (`idea` → `writing` → `scripted` → `recorded`, plus `failed`), title, angle, format, thoughts
  (Joe's notes, appended per rewrite), style, model_choice (`local` or a Models-page model id),
  product_ids_json, script_json (intro, segments[{hook, body[], close}], outro, youtube_title,
  youtube_description), warnings_json, error, video_id, created_at, updated_at.
  `social_founder_videos` gains `script_id`.
- **Model choice:** a select listing "Local model (<name from model file>)" plus every active
  Models-page text model (Grok among them). Default local; the page remembers the last choice.
  Local uses `primary_provider`; others use `RegistryModelProvider`. Structured JSON output through the
  same structured-call path the router uses (schema validation + one repair round).
- **Jobs:** `founder.ideas` and `founder.script` on the `llm` lane, so long generations never block a
  request; the page polls while anything is `writing`.
- **Prompt inputs:** Joe's thoughts (highest priority), brand voice + compliance rules, founder
  name/bio, chosen products via `products_block` without prices (prices differ by country), and —
  when Joe picks none — a shortlist of products sold in both markets; titles of existing scripts and
  videos so ideas don't repeat; `script_minutes` and `clips_per_video`.
- **Products:** both-market products preferred in the shortlist; a product Joe picks is always
  allowed. No prices in scripts.
- **Settings:** `FounderVideoSettings.script_minutes` (default 8). Segment count = `clips_per_video`.
- **UI:** a "Scripts" section on the Founder Videos page: the thoughts box + model + count →
  "Get ideas"; idea cards ("Write script", delete); script cards (style, read view, edit, rewrite with
  notes, copy YouTube title/description, status). The add-video forms gain a "Recorded from script"
  select.

## Calls made after the builder check (mine; Joe approved the design summary 2026-12-10)

- **Room is booked now**, so build order is: ideas + scripts + read view first, video linking last.
  Joe records today from the stopgap PDF; its 8 scripts are also saved as JSON
  (`~/Documents/Bio Luxe Lab Scripts/2026-12-10/founder-scripts-batch-1.json`, same shape as
  `script_json`) and imported into the studio once it exists, so those videos can be linked too.
- **Linking happens in two places:** the YouTube-link form ("Recorded from script" select — Joe's
  main path, he uploads to YouTube himself) and a "Recorded from script" select on each video card,
  for drop-folder recordings (too big for the upload form) after the folder picks them up. Linking
  sets the video's script, products and note; clip captions are written later (after clipping), so
  they use it. A full YouTube post already planned from a drop-folder filename is not rewritten.
- **Script YouTube title/description** are for Joe to paste when he uploads; on the engine-posted
  path they only feed the brief (no "text already written" path).
- **One model, no chain:** generation uses only the chosen provider (no writer/fallback chain), with
  the structured-JSON validation + one repair round, and a `max_tokens` large enough for a long
  word-for-word script (a setting).
- Compliance rules outrank Joe's thoughts (as `compliance_rules` already says).

## Left to the builder

- Exact prompt wording; shortlist size and ranking (reuse an existing ranking if cheap).
- Whether edit-by-hand is per field or one form; read-view route shape.
- Limits (ideas per request, thoughts length) as settings or schema bounds, whichever matches the
  surrounding code.
