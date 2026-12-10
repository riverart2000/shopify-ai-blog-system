# Founder Video Script Studio Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Joe types his thoughts, picks a model (local or a Models-page model such as Grok) and gets video ideas; for any idea he picks a delivery style and gets a clip-shaped script he can rewrite, edit, read large in the room, and link to the video it became.

**Architecture:** A new `social_founder_scripts` table and DB module; a service module `services/social_engine/founder/scripts.py` that calls exactly one chosen model through a single-provider `LLMRouter` with structured JSON output; two `llm`-lane jobs; a new API router; a "Scripts" section on the Founder videos page plus a script page.

**Tech Stack:** Python 3 / FastAPI / aiosqlite / pydantic (server), React Router + Shopify Polaris-style house components (app), pytest + pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-10-founder-video-script-studio-design.md`

## Global Constraints

- Run server tests with `cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q`; app checks with `cd ai-blog-generator-app && npm run typecheck && npm run lint`.
- No hardcoded model names or lengths in code: lengths and limits are `FounderVideoSettings` fields; the local model label comes from `settings.ai.model`.
- One model, no chain: generation uses only the chosen provider. A failure shows on the script (or ideas banner) with the provider's error; nothing silently switches model.
- Compliance rules (`compliance_rules(voice)`) outrank Joe's thoughts; scripts never contain prices.
- Segment count = `founder_videos.clips_per_video`. Total length aims at `founder_videos.script_minutes`.
- Styles and their exact prompt instructions:
  - `mix` (default): "Hook and close are the exact words to say. Body is 3-5 short talking points, not full sentences, with prop or demo cues in CAPITALS (for example PICK UP the roller)."
  - `word_for_word`: "Hook, body and close are all the exact words to say. Body is 4-8 full spoken sentences, one per item."
  - `bullets`: "Everything is talking points: hook and close are a few words to riff on, body is 3-5 short points."
- Script statuses: `idea` → `writing` → `scripted` → `recorded`; `failed` (with `error`). Model choice values: `"local"` or a Models-page text model id.
- Never commit secrets; never manage production with `service.sh`; run `graphify update .` after code changes.

## Review Focus

1. A long word-for-word script cut off by the token limit (invalid JSON) → one repair round, then the script shows `failed` with a readable error — never stuck in `writing`.
2. The job is killed by its timeout or cancelled mid-generation → the row ends `failed`, not `writing` forever (test in Task 2).
3. The chosen Models-page model was deleted or is not a text model → script `failed` with that message; the local model is not tried (test in Task 2).
4. "Write"/"Rewrite" pressed twice, or while already writing → one job; the second request is refused with a clear message (test in Task 3).
5. A script deleted after its video was linked → the video keeps working; its card just shows no script (test in Task 3).

---

### Task 1: Storage and settings

**Files:**
- Modify: `ai-blog-generator-python-server/db/social_engine/schema.py` (add `_V8_FOUNDER_SCRIPTS`, `Migration(8, "founder video scripts", _V8_FOUNDER_SCRIPTS)`)
- Create: `ai-blog-generator-python-server/db/social_engine/founder_scripts.py`
- Modify: `ai-blog-generator-python-server/db/social_engine/founder.py` (`_COLUMNS` gains `"script_id"`)
- Modify: `ai-blog-generator-python-server/services/social_engine/settings.py` (`FounderVideoSettings`)
- Test: `ai-blog-generator-python-server/test_social_engine_founder_scripts.py` (new)

**Interfaces:**
- Produces (DB, `db.social_engine.founder_scripts`, same style as `founder.py`; JSON fields `product_ids`→`product_ids_json`, `script`→`script_json` (dict, default `{}`), `warnings`→`warnings_json` (list)):
  - `async create_script(store_id: str, script: dict) -> str` (id prefix `fs`)
  - `async get_script(store_id: str, script_id: str) -> dict | None`
  - `async list_scripts(store_id: str, *, limit: int = 200) -> list[dict]` (newest first)
  - `async update_script(store_id: str, script_id: str, **fields) -> bool`
  - `async delete_script(store_id: str, script_id: str) -> bool`
- Table `social_founder_scripts`: `id TEXT PK, store_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'idea', title, angle, format, thoughts, style (DEFAULT 'mix'), model_choice (DEFAULT 'local'), product_ids_json (DEFAULT '[]'), script_json (DEFAULT '{}'), warnings_json (DEFAULT '[]'), error, video_id` (TEXT NOT NULL DEFAULT ''), `created_at`, `updated_at` INTEGER; index `(store_id, created_at)`. Same migration: `ALTER TABLE social_founder_videos ADD COLUMN script_id TEXT NOT NULL DEFAULT '';`
- Settings: `FounderVideoSettings.script_minutes: int = Field(8, ge=2, le=30)`, `script_max_tokens: int = Field(8192, ge=1024, le=32768)`, `ideas_max: int = Field(12, ge=1, le=30)`, `idea_products: int = Field(30, ge=5, le=100)` (shortlist size when Joe picks none).

- [ ] **Step 1: Write the failing tests** `test_schema_has_founder_scripts` (schema version ≥ 8, `social_founder_scripts` exists, `social_founder_videos` has `script_id`) and `test_script_rows_round_trip` (create with `product_ids=["p1"]`, `script={"intro": "hi", "segments": []}` → get returns them decoded, status `idea`; update `status="scripted", warnings=["x"]` → read back; list newest first; delete → None). Use the `se_db` fixture.
- [ ] **Step 2: Run** `../.venv/bin/python -m pytest -q test_social_engine_founder_scripts.py` — Expected: FAIL (import error / no table).
- [ ] **Step 3: Implement** the migration, DB module, `script_id` column in `founder.py` `_COLUMNS`, and the four settings fields.
- [ ] **Step 4: Run** the same command — Expected: PASS; then the full server suite — Expected: all pass (existing schema-version assertions updated to 8 if any).
- [ ] **Step 5: Commit** `git commit -m "Founder scripts: table, storage and settings"`

### Task 2: Ideas and scripts from one chosen model

**Files:**
- Create: `ai-blog-generator-python-server/services/social_engine/founder/scripts.py`
- Modify: `ai-blog-generator-python-server/services/social_engine/pipeline/handlers.py` (two jobs)
- Test: `ai-blog-generator-python-server/test_social_engine_founder_scripts.py`

**Interfaces:**
- Consumes: Task 1 DB functions and settings; `primary_provider`, `RegistryModelProvider`, `LLMRouter` (`ai/llm.py`); `voice_rules`, `compliance_rules`, `products_block(..., include_price=False)` (`ai/prompts.py`); `claim_issues` (`ai/guard.py`); `sold_in_market(product, "both")` (`markets.py`); `product_store.get_products`, `list_publishable_products`.
- Produces:
  - Schemas: `IdeaOut(title: str, angle: str, format: str, product_ids: list[str] = [])`, `IdeasOut(ideas: list[IdeaOut])`, `SegmentOut(hook: str, body: list[str], close: str)`, `ScriptOut(intro: str, segments: list[SegmentOut], outro: str, youtube_title: str, youtube_description: str)`.
  - `STYLES: dict[str, str]` — the three exact instructions from Global Constraints.
  - `async model_choices(sctx) -> list[dict]` → `[{"id": "local", "label": f"Local model ({settings.ai.model})"}] + [{"id": m["id"], "label": m["name"]} for active text models]`.
  - `def router_for(sctx, choice: str) -> LLMRouter` — `LLMRouter(provider, None, store_id=..., settings=ai, writer=None)` with `primary_provider(ai)` for `"local"`, else `RegistryModelProvider(store_id, choice)`.
  - `async generate_ideas(sctx, *, thoughts: str, product_ids: list[str], count: int, model_choice: str) -> list[str]` — creates `min(count, ideas_max)` rows with status `idea`, `thoughts`, `model_choice`; idea product ids not in the offered set are dropped; zero ideas → `ValueError` (repair round).
  - `async write_script(sctx, script_id: str) -> dict` — status `writing` → `scripted` with `script`, `warnings` (claim issue messages over all script text), `error=""`; on any exception or `asyncio.CancelledError`: status `failed`, `error=str(exc)`, re-raise. Postprocess: `len(segments) != clips_per_video` or an empty hook/close → `ValueError` (repair round). `max_tokens=script_max_tokens`.
  - `def script_text(script: dict) -> str` (all spoken text, newline-joined) and `def script_summary(row: dict, limit: int = 1200) -> str` (angle + each segment hook; used as the video note in Task 3).
  - `async import_scripts(sctx, items: list[dict]) -> list[str]` — items shaped like the stopgap JSON (`title, angle, format, product_ids, style, script`); creates `scripted` rows with warnings computed.
  - Jobs: `@job("founder.ideas", lane="llm", max_attempts=1, timeout_seconds=900)` payload `{thoughts, product_ids, count, model_choice}`; `@job("founder.script", lane="llm", max_attempts=1, timeout_seconds=1500)` payload `{script_id}`.
- Prompt content (wording left to the implementer): system = voice rules + compliance rules + founder name/bio + "You write scripts for short founder videos recorded seated in a podcast room"; user = Joe's thoughts first, labelled as his; products block without prices (chosen products, else the `idea_products` newest publishable products that are `sold_in_market(p, "both")`); titles of existing scripts and videos to avoid repeats; targets: `clips_per_video` segments, each a stand-alone clip of about `(script_minutes*60 - 40) / clips_per_video` seconds, intro ≤20 s, ~150 spoken words a minute; the style instruction.

- [ ] **Step 1: Write the failing tests** (use `FakeLLM` from `test_social_engine_ai.py` and the `founder_store` fixture pattern from `test_social_engine_founder.py`, `clips_per_video=2`):
  - `test_ideas_from_thoughts`: reply with 3 ideas (one product id `"nope"`), `count=2` → 2 rows, status `idea`, `model_choice=="local"`, thoughts stored, `"nope"` dropped; `"my mornings on the mat"` (the thoughts) and `"Acupressure Mat"` appear in the prompt; `"£"` does not.
  - `test_script_in_mix_style`: idea row → `write_script` with a 2-segment reply → status `scripted`, `script["segments"][0]["hook"]` saved, `warnings == []`; prompt contains `STYLES["mix"]`.
  - `test_wrong_segment_count_is_repaired`: replies 1 segment then 2 → `scripted`, 2 model calls.
  - `test_health_claims_become_warnings`: a body line "this cures back pain" → `scripted` and `warnings` non-empty.
  - `test_failure_marks_failed_and_never_switches_model`: settings `ai.fallback_model_id` set to a registry model; FakeLLM replies `httpx.Response(500)` → `write_script` raises, row `failed` with non-empty `error`; monkeypatched `RegistryModelProvider.complete` was never called.
  - `test_chosen_registry_model_is_used_alone`: `model_choice` = a registry id; monkeypatch `RegistryModelProvider.complete` to return a valid `LLMResponse` → `scripted`; FakeLLM received 0 requests. And a missing registry id → `failed`, error mentions it.
  - `test_cancelled_generation_is_not_left_writing`: provider raising `asyncio.CancelledError` → row `failed`, error says it was stopped.
  - `test_import_stopgap_scripts`: two items → two `scripted` rows with their segments.
- [ ] **Step 2: Run** the test file — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `founder/scripts.py` and the two job handlers (thin wrappers that `load_store_context` and call `generate_ideas` / `write_script`).
- [ ] **Step 4: Run** the test file, then the full server suite — Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "Founder scripts: ideas and scripts from the chosen model"`

### Task 3: API and linking scripts to videos

**Files:**
- Create: `ai-blog-generator-python-server/routes/social_engine/founder_scripts.py` (register in `routes/social_engine/__init__.py` `ROUTERS`)
- Modify: `ai-blog-generator-python-server/routes/social_engine/founder.py` (`UrlRequest.script_id`, new link route, `_decorate` adds `script_id`/`script_title`)
- Modify: `ai-blog-generator-python-server/services/social_engine/founder/scripts.py` (`link_script`)
- Test: `ai-blog-generator-python-server/test_social_engine_founder_scripts.py` (call route functions directly, as `test_social_engine_pipeline.py` does)

**Interfaces:**
- Consumes: Task 2 functions; `enqueue` (`services/social_engine/jobs/queue.py`); `db.social_engine.jobs.list_jobs`.
- Produces (all under `/api/social-engine`, `store_id` optional as elsewhere):
  - `GET /founder-scripts` → `{scripts: [...rows], ideas: {pending: bool, error: str}, model_choices, styles: [{"id","label"}], last_model: str, settings: {script_minutes, clips_per_video, ideas_max}}` — `ideas.pending` = a `founder.ideas` job queued/running; `ideas.error` = the error of the most recent `founder.ideas` job if it failed; `last_model` = newest script's `model_choice` or `"local"`.
  - `POST /founder-scripts/ideas` body `IdeasRequest(thoughts: str ≤4000 = "", product_ids: list[str] = [], count: int 1..ideas_max, model: str = "local")` → enqueue `founder.ideas` (dedupe `founder:ideas:{sid}`) → `{ok, already_queued}`.
  - `GET /founder-scripts/{id}` → `{script: row}` (404 if missing).
  - `POST /founder-scripts/{id}/write` body `WriteRequest(style: Literal["mix","word_for_word","bullets"], model: str, notes: str ≤4000 = "")` → refuses with `ValidationError("This script is already being written.")` when status is `writing`; appends notes to `thoughts` (blank line between); sets style, model_choice, status `writing`; enqueue `founder.script` (dedupe `founder:script:{id}`).
  - `POST /founder-scripts/{id}/edit` body `EditRequest(title: str 1..200, script: ScriptOut)` → saves, recomputes warnings, status `scripted` unless `recorded`.
  - `POST /founder-scripts/{id}/delete`.
  - `async link_script(sctx, video_id: str, script_id: str) -> dict` (service): video gets `script_id`, `title = script.youtube_title or row.title`, `product_ids` = script's when the video has none, `note = script_summary(row)` (prefixed by the video's existing note if any); script gets `status="recorded"`, `video_id`. Raises `NotFoundError` for a missing video or script.
  - `POST /founder-videos/{video_id}/script` body `{script_id}` → `link_script`; `POST /founder-videos/url` with `script_id` → `ingest_url` then `link_script`.

- [ ] **Step 1: Write the failing tests:**
  - `test_write_twice_is_refused`: `write` route on a `writing` row → `ValidationError`; first call on an `idea` row enqueues one job and sets `writing`, notes appended to thoughts.
  - `test_link_from_youtube_link`: `add_youtube_url(UrlRequest(url=..., script_id=sid))` (with the `fake_postiz` fixture) → video `title == youtube_title`, `product_ids` from script, note contains the first hook; script `recorded` with `video_id`.
  - `test_link_existing_video_and_delete_script`: link via the video route; delete the script → `list_founder_videos` still returns the video with `script_title == ""`.
  - `test_list_reports_ideas_pending_and_error`: a queued `founder.ideas` job → `ideas.pending`; a failed one → `ideas.error` is its error.
  - `test_edit_rechecks_claims`: edit with "cures" in a hook → `warnings` non-empty.
- [ ] **Step 2: Run** the test file — Expected: FAIL.
- [ ] **Step 3: Implement** the router, the link route, `UrlRequest.script_id`, `_decorate` fields, `link_script`.
- [ ] **Step 4: Run** the test file, then the full server suite — Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "Founder scripts: API and linking to videos"`

### Task 4: The Scripts section and script page in the app

**Files:**
- Modify: `ai-blog-generator-app/app/routes/app.social.founder-videos.tsx` (Scripts section; `add_url` sends `script_id`; video card "Recorded from script" select; new intents `ideas`, `write`, `delete_script`, `link_script`; loader also fetches `/founder-scripts`; poll while ideas pending or any script `writing`)
- Create: `ai-blog-generator-app/app/routes/app.social.founder-scripts.$scriptId.tsx` (script page)
- Modify: `ai-blog-generator-app/app/components/social/social.css` (read view + `@media print`)

**Interfaces:**
- Consumes: Task 3 endpoints; house UI (`Card`, `Banner`, `Badge`, `Field`, `Hidden`, `ActionBanner`, `ProductPicker`, `runIntent`, `seFetch`).
- Produces: none for later tasks.

Page behaviour:
- **Scripts section** (top of the page, above videos): "Your thoughts" textarea (placeholder: a theme, a story, an opinion, what customers ask), `ProductPicker` (optional), model select (`model_choices`, default `last_model`), number of ideas (default 6, max `ideas_max`), "Get ideas". Banner while `ideas.pending`; critical banner with `ideas.error`.
- **Idea / script cards:** title, format, angle, status badge, products, warnings count; for `idea`/`failed`: style select (Mix default, Word for word, Bullet points) + model select + "Write script"; `failed` shows `error`; every card: "Open" (script page) and "Delete".
- **Script page** `/app/social/founder-scripts/:scriptId`: large-print read view (intro, numbered segments with **hook**, body list, **close**, outro; ≥20px body), YouTube title and description each with a Copy button, warnings banner, "Print" (`window.print()`, print CSS hides everything but the read view), "Rewrite with my notes" form (notes textarea + style + model), "Edit" mode (title, intro, outro, per segment hook / body as one line per point / close, YouTube title / description) saving through `/edit`. Polls while `writing`.
- **Linking:** the YouTube-link form gains "Recorded from script" (scripted scripts not yet recorded); each video card without a script gains the same select + "Link".

- [ ] **Step 1: Implement** the page changes and the script route.
- [ ] **Step 2: Run** `cd ai-blog-generator-app && npm run typecheck && npm run lint && npm run build` — Expected: no errors.
- [ ] **Step 3: Check it in the running app after deploy (Task 5)**: ideas from a short thought with the local model, write one script, open, edit a line, print preview.
- [ ] **Step 4: Commit** `git commit -m "Founder scripts: Scripts section and script page"`

### Task 5: Import the stopgap batch, docs, ship

**Files:**
- Create: `scripts/social/2026-12-10-import-founder-scripts.py` (reads a JSON path argument; runs `import_scripts` against the store; dry run by default, `--apply` writes; prints titles only)
- Modify: `docs/social-engine/founder-videos.md` (new "Scripts" section: flow, styles, model choice, linking, settings)

- [ ] **Step 1:** Full server suite and app checks green; `graphify update .`.
- [ ] **Step 2:** Deploy (`npm run build`, `.runtime/m5/venv/bin/python scripts/m5/deploy-release.py --plan`, then `--deploy`); confirm schema version 8 live.
- [ ] **Step 3:** Run the import script dry, then `--apply` with `~/Documents/Bio Luxe Lab Scripts/2026-12-10/founder-scripts-batch-1.json` using the production environment (CLAUDE.md "Scripts that read live store data") — Expected: 8 titles imported, `scripted`.
- [ ] **Step 4:** Live check (Task 4 Step 3) with the local model; push to GitHub; check the GitHub test run.
- [ ] **Step 5: Commit** `git commit -m "Founder scripts: import batch 1, docs"`
