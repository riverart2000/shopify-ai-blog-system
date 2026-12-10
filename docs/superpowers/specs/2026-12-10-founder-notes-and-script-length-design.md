# Founder video studio: saved notes and script length (short design)

**Why.** Joe's thoughts are long and take a while to type; he wants to save them, come back later and
carry on. He also wants to choose roughly how long each script is. The notes are also the future source
for the PDF book (lead magnet), so they live on the server, not in the browser.

**Approaches.** (1) Browser-only autosave (localStorage): tiny, but lost across devices and useless for
the book. (2) **Server-side notes with autosave (chosen)**: works from phone and Mac, feeds the book later.
(3) One single server draft: simpler, but Joe said "them" (several thoughts).

## Saved notes
- Table `social_founder_notes(id, store_id, body, created_at, updated_at)` (migration v9). No stored
  title: the list shows the first line.
- API under `/api/social-engine`: `GET /founder-notes` (newest edited first), `POST /founder-notes`
  `{id?, body}` (create when no id; empty body with no id is refused), `POST /founder-notes/{id}/delete`.
- Page: "Your thoughts" becomes the open note. It saves itself a short time after typing stops
  (`founder_videos.note_autosave_seconds`), shows Saving… / Saved / the error, and never sends a second
  save while one is in flight (so the first save can't create two notes). A list of notes above it:
  open one to carry on, "New note", Delete. "Get ideas" uses the open note's text; the note stays.
- Long thoughts: thoughts and notes may be up to `founder_videos.note_max_chars` (20,000).

## Script length
- Write and Rewrite forms get "Length (minutes)", default `script_minutes`, bounds
  `script_minutes_min` / `script_minutes_max` (settings). Stored on the script (`minutes`, 0 = the
  setting) so a rewrite keeps it. Segment count stays `clips_per_video`; each part's seconds follow
  the chosen length.

## Left to the builder
Exact layout of the notes list; the read-only and polling behaviour of the textarea while a note is open.
