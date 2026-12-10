# Founder videos — record once, post everywhere (added 2 November 2026)

Joe records long, natural phone videos (on the acupressure mat, the massage gun after a run,
why he wears the wide-toe shoes). The engine posts each one in full to YouTube, has Postiz cut
it into short clips, and schedules the clips across the video channels. Every post waits in
the approval queue first (`founder_videos.approval_mode = manual`).

## Why YouTube is in the middle

Postiz Cloud's clipping endpoint accepts **YouTube URLs only** (`POST /clipping` answers 400
"Only YouTube videos can be clipped" for anything else). So a dropped file is first published
to YouTube by the engine as a `founder_video` post; once Postiz reports the YouTube URL back
(reconcile / webhook → `social_post_targets.release_url`), clipping starts. A YouTube link
pasted in the app skips straight to clipping.

## Ways in

| Route | Limit | Best for |
|---|---|---|
| Drop folder on the M5: `~/Bio Luxe Lab Videos` (a READ ME is written into it) | none | phone recordings AirDropped to the Mac |
| Social Autopilot → Founder videos → paste a YouTube link | — | videos already on the channel |
| Social Autopilot → Founder videos → upload | ~95 MB (Cloudflare request body limit through the tunnel) | short clips, tests |

Files are picked up by the `founder.scan` periodic job (every 5 minutes, also triggered by
"Check now" and after a URL is added) once they have been untouched for 90 seconds. The file
is moved into media storage (`data/social_engine/media/<store>/founder/<id>/original.<ext>`)
and a marker text file is left in `Processed/`. The product link is matched from the words in
the filename or note (two title words must match, one for single-word titles); otherwise the
link is the storefront.

## State machine (`social_founder_videos.status`)

`new` → `awaiting_youtube` (full post planned; waiting for its YouTube release URL, or a pasted
URL waiting for a free Postiz clipping slot) → `clipping` (Postiz job running, polled every 5
min) → `done` (clip posts planned) / `failed` (reason in `error`; "Retry" in the app resets it).

Postiz caps: one clipping at a time (429 → retried after 15 min), 20 starts a day, 120 clipping
minutes a month on the Team plan (402 → failed with a message). Recordings over
`max_source_minutes` (40) are refused up front so one video cannot burn the month.

## What the posts look like

- `founder_video`: the original file as pre-made media on the channels in
  `full_video_providers` (YouTube by default, visibility `youtube_visibility`), caption written
  in the founder's voice from the title and note.
- `founder_clip`: one post per clip on `clip_providers` (TikTok, Instagram, YouTube Shorts,
  Facebook, Pinterest), `clip_days_apart` days apart, the clip's Postiz media id reused so
  nothing is re-uploaded, Postiz's suggested clip title and summary fed into the caption brief.
  Pinterest gets the clip thumbnail as the pin cover.

Both go through the normal generate → guard → AI review → approval → publish pipeline;
`options.premade_media` is what tells `pipeline/generate.py` not to render a template video.

## Scripts (added 10 December 2026)

The top of the Founder videos page is a script studio for recording days.

0. **Notes.** "Your thoughts" is a saved note (`social_founder_notes`, migration v9). It saves itself
   `note_autosave_seconds` after typing stops. The list above it opens older notes to carry on writing,
   on any device. Notes can be up to `note_max_chars` long. They are also the planned source for the
   PDF book.
1. **Ideas.** Write your thoughts (a theme, a story, an opinion, what customers ask), optionally pick
   products, choose the model and how many ideas, then press "Get ideas". With no products picked, the
   model is offered products sold in both the UK and the US, because posts go to every account. Ideas
   avoid titles you already have.
2. **Script.** On each idea, choose a style and a model, then press "Write script". The styles are:
   - **Mix** (the default): hooks and closes word for word, talking points between, prop cues in CAPITALS.
   - **Word for word.**
   - **Bullet points only.**

   A script has a spoken intro and outro plus `clips_per_video` parts. Each part is a short clip on its
   own (hook, points, close), because Postiz picks the clips itself. It also has a YouTube title and
   description to paste when you upload. Health-claim wording is flagged as warnings on the script.
3. **Script page.** This is a large-print read view. "Print" prints only the script. "Copy title" and
   "Copy description" copy the YouTube text. "Rewrite with my notes" adds your notes to the script's
   thoughts and writes it again. "Edit" lets you change any line by hand.
4. **Linking.** When you paste a YouTube link, choose "Recorded from script". For a drop-folder
   recording, use the "Link" select on its card once the folder has picked it up. The video takes the
   script's YouTube title, its products (if it had none) and a summary of the parts as its note, so the
   clip captions are written from what was said. A full YouTube post already planned from a drop-folder
   filename is not rewritten.

**Models.** "Local" is the shared local model (`~/.config/local-ai/model.json`). Any active text model
on the Models page (for example Grok) can be chosen instead. Only the chosen model is used, with no
writer or fallback chain. When it fails, the error shows on the script (or above the ideas), and you can
try again or pick the other model.

**Settings** (`founder_videos` in Social Autopilot settings):

| Setting | Default | What it controls |
| --- | --- | --- |
| `script_minutes` | 8 | Default length of a script; each script can choose its own (kept on the script) |
| `script_minutes_min` / `script_minutes_max` | 2 / 20 | Lengths the page offers |
| `note_max_chars` | 20000 | Longest note, and longest thoughts sent for ideas |
| `note_autosave_seconds` | 2 | A note saves itself this long after typing stops |
| `script_intro_seconds` | 20 | Length of the spoken intro and outro |
| `words_per_minute` | 150 | Speaking pace the length targets assume |
| `script_max_tokens` | 8192 | Room for a long word-for-word script |
| `model_timeout_seconds` | 600 | How long ideas and scripts wait for the chosen model (Grok's own Models-page timeout is left alone) |
| `ideas_max` / `ideas_default` | 12 / 6 | Most ideas per request / the page's starting number |
| `idea_products` | 30 | Products offered to the model when none are picked |
| `idea_market` | both | Where those products must be sold (a market code, or `both`) |
| `youtube_title_chars` | 70 | Longest YouTube title the script asks for |
| `summary_chars` | 1200 | Length of the script summary a linked video carries as its note |

**Jobs.** Two jobs run on the `llm` lane, one at a time with the other model work:
- `founder.ideas`, deduplicated per store.
- `founder.script`, deduplicated per script.

A script interrupted while being written ends as `failed`. If the process dies mid-write, the
script shows `failed` ("Stopped before…") once its job has gone, so it can be written again. Editing
is refused while a script is being written. Deleting a script unlinks its video, and deleting a video
puts its script back to ready.

**Import.** `scripts/social/2026-12-10-import-founder-scripts.py <file.json> [--apply]` imports scripts
written elsewhere (for example the 10 December batch in `~/Documents/Bio Luxe Lab Scripts/2026-12-10/`)
as ready scripts. Titles that already exist are skipped.

## Code

- `services/social_engine/founder/ingest.py` — intake, product matching, state machine
- `db/social_engine/founder.py`, schema migration v2 — `social_founder_videos`
- `routes/social_engine/founder.py` — `/api/social-engine/founder-videos[...]`
- `app/routes/app.social.founder-videos.tsx` — the page; nav entry in `app.social.tsx`
- `services/social_engine/founder/scripts.py`, `db/social_engine/founder_scripts.py`, migration v8 —
  ideas, scripts, linking (`social_founder_scripts`, `social_founder_videos.script_id`)
- `routes/social_engine/founder_scripts.py` — `/api/social-engine/founder-scripts[...]`
- `app/components/social/FounderScripts.tsx`, `app/routes/app.social.founder-scripts.$scriptId.tsx` — Scripts
  section and the script page
- `test_social_engine_founder_scripts.py` — storage, ideas, styles, repair, one-model rule, cancel, linking, API
- `test_social_engine_founder.py` — matching, URL parsing, the full file → YouTube → clips flow
  with a fake Postiz client, busy/no-minutes handling, duplicates and over-long recordings
