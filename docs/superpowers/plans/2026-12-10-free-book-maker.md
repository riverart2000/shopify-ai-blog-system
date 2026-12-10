# Free Book Maker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make short PDF books in Social Autopilot from Joe's notes and scripts (or upload a ready-made PDF), with a Grok Image cover, and give them away on a "Free guides" page on bioluxelab.com where each email signup is tagged with the chosen book.

**Architecture:** New `social_founder_books` table and a `founder/books.py` service reuse the script studio's one-model router for planning and chapters; `founder/book_render.py` turns a book into cover/PDF with headless Chrome; `founder/book_shopify.py` uploads files and keeps a `free_book` metaobject per book plus a shop metafield list that orders the page; the signup goes storefront → app proxy route → backend → Admin API customer upsert with consent and tags. One storefront script adds the page, section and footer link.

**Tech Stack:** Python FastAPI + aiosqlite, Pydantic; Shopify Admin GraphQL; headless Chrome; React Router (Shopify embedded app); Liquid.

**Spec:** `docs/superpowers/specs/2026-12-10-free-book-maker-design.md`

## Global Constraints

- Server tests: `cd ai-blog-generator-python-server && ../.venv/bin/python -m pytest -q`; app: `cd ai-blog-generator-app && npm run typecheck && npm run lint && npm run build`.
- No hardcoded values: lengths, limits, paths (Chrome), Shopify type/namespace/key, tag names, page handle live in a new `FounderBooksSettings` (`founder_books` in Social Autopilot settings).
- Text generation uses only the chosen model: `router_for(sctx, choice)` from `founder/scripts.py`, with `founder_videos.model_timeout_seconds`. Cover art uses only the chosen Models-page image model.
- No prices anywhere in a book. Health-claim warnings use `claim_issues`; **publish is refused while any warning remains**.
- The PDF link is never written to Shopify metaobjects or the page HTML; only the signup reply carries it.
- Every new Social Autopilot router: `APIRouter(prefix="/api/social-engine", dependencies=[Depends(require_api_key)])` (the router test already enforces it).
- Book statuses: `draft` → `planning` → `planned` → `writing` → `written`; `failed` (with `error`); a ready-made book is `ready`. A status `planning`/`writing` with no live job shows as `failed` ("Stopped before it finished…"), as scripts do.

## Review Focus

1. Chapter writing dies half-way (crash, timeout) → finished chapters are kept, the book shows `failed`, and "Write chapters" carries on from the first unwritten chapter.
2. An email that is already a customer (buyer, subscriber, second book) → tags are added (not replaced), consent set to subscribed, the PDF link returned.
3. Publishing again after edits → the same metaobject is updated (no duplicate on the page), the PDF/cover files are re-uploaded, the page order stays the app's order.
4. Signup for a book that is unpublished/unknown, a bad email, or the honeypot filled → a clear refusal, no customer written.
5. Chrome missing or failing → the PDF/cover job fails with a message naming the Chrome path setting; nothing half-written is published.

---

### Task 1: Storage and settings

**Files:**
- Modify: `ai-blog-generator-python-server/db/social_engine/schema.py` (`_V10_FOUNDER_BOOKS`, `Migration(10, "founder books", ...)`)
- Create: `ai-blog-generator-python-server/db/social_engine/founder_books.py`
- Modify: `ai-blog-generator-python-server/services/social_engine/settings.py` (`FounderBooksSettings`, field `founder_books` on the engine settings)
- Test: `ai-blog-generator-python-server/test_social_engine_founder_books.py`

**Interfaces:**
- Produces: table columns `id, store_id, handle, kind ('written'|'ready'), status, title, subtitle, blurb, direction, note_ids_json, script_ids_json, model_choice, chapters_count, outline_json, chapters_json, cover_prompt, cover_model_id, cover_art_path, cover_path, pdf_path, published, sort, metaobject_id, cover_url, pdf_url, warnings_json, error, created_at, updated_at`; unique `(store_id, handle)`.
- `create_book(store_id, book: dict) -> str` (id prefix `fb`, handle made unique by suffixing `-2`, `-3`…), `get_book`, `get_book_by_handle(store_id, handle)`, `list_books(store_id)` (order `sort, created_at`), `update_book(store_id, id, **fields) -> bool`, `delete_book`. JSON columns decode to `note_ids`, `script_ids`, `outline`, `chapters`, `warnings`.
- `FounderBooksSettings`: `chapters_default=6 (3..12)`, `chapters_min=3`, `chapters_max=12`, `chapter_words=900 (200..3000)`, `book_max_tokens=8192`, `chrome_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`, `cover_model_id=""` (empty = first active image model), `metaobject_type="free_book"`, `list_namespace="custom"`, `list_key="free_books"`, `tags=["newsletter", "free-book"]`, `tag_prefix="book-"`, `page_handle="free-guides"`, `upload_max_mb=40`, `signup_per_ip_per_hour=10`.

- [ ] **Step 1:** Tests `test_schema_has_books` (columns above, schema_version 10), `test_book_crud_and_unique_handles` (two books titled the same get `morning-mat` and `morning-mat-2`; JSON round-trip; list order by `sort`).
- [ ] **Step 2:** Run — Expected: FAIL (module missing).
- [ ] **Step 3:** Implement migration, module, settings.
- [ ] **Step 4:** Run the file + full suite — Expected: PASS.
- [ ] **Step 5:** Commit `Free books: storage, migration v10, settings`.

### Task 2: Planning and writing chapters

**Files:**
- Create: `ai-blog-generator-python-server/services/social_engine/founder/books.py`
- Modify: `ai-blog-generator-python-server/services/social_engine/pipeline/handlers.py` (jobs `founder.book_plan`, `founder.book_write`, `founder.book_chapter` on lane `llm`, `max_attempts=1`, timeout 1500; `founder.book_write` timeout 3600)
- Test: `test_social_engine_founder_books.py`

**Interfaces:**
- Consumes: `router_for`, `LOCAL`, `warnings_for`-style claim check (write `book_warnings(sctx, book) -> list[str]` over title/subtitle/blurb/chapters), `products_block(include_price=False)`, notes/scripts DB.
- Produces: `async plan_book(sctx, book_id) -> dict` (status `planning` → `planned`; sets title, subtitle, blurb, outline of exactly `chapters_count` items {title, summary}; repair if count differs); `async write_chapters(sctx, book_id) -> dict` (status `writing`; writes each chapter whose body is empty, saving after each; → `written` with warnings); `async rewrite_chapter(sctx, book_id, index: int, notes: str) -> dict`; `source_text(sctx, book) -> str` (selected notes' bodies + selected scripts' angle/hooks/body, capped at `founder_videos.note_max_chars`); every failure path sets `failed` + `error` and re-raises (CancelledError → "Stopped before it finished").

- [ ] **Step 1:** Tests with `FakeLLM`: `test_plan_from_notes_and_scripts` (prompt contains a note body and a script hook, no "£"; outline length = chapters_count), `test_write_saves_each_chapter_and_resumes` (2-chapter book; FakeLLM reply 1 ok, reply 2 HTTP 500 → book `failed`, chapter 1 kept; second run writes only chapter 2 → `written`), `test_chapter_claims_warn`, `test_rewrite_one_chapter_keeps_others`.
- [ ] **Step 2:** Run — FAIL. **Step 3:** Implement. **Step 4:** Run file + suite — PASS.
- [ ] **Step 5:** Commit `Free books: plan and write chapters with the chosen model`.

### Task 3: Cover and PDF

**Files:**
- Create: `ai-blog-generator-python-server/services/social_engine/founder/book_render.py`
- Modify: `handlers.py` (jobs `founder.book_cover`, `founder.book_pdf` on lane `default`, timeout 600)
- Test: `test_social_engine_founder_books.py`

**Interfaces:**
- Produces: `book_html(sctx, book, products) -> str` (cover page with the art as background and the typeset title/subtitle; contents; chapters; closing page listing featured products by title + storefront URL and the shop URL, no prices; brand colours/fonts; all text HTML-escaped); `cover_html(sctx, book) -> str`; `async make_cover(sctx, book_id, prompt: str, model_id: str) -> dict` (image model → `cover_art_path`; Chrome screenshot of `cover_html` → `cover_path`); `async make_pdf(sctx, book_id) -> dict` (refuses with `ValidationError` unless written/ready content and a cover exist; Chrome `--print-to-pdf` → `pdf_path`); `run_chrome(sctx, args: list[str]) -> None` (raises `ConfigurationError` naming `founder_books.chrome_path` when missing, `ExternalServiceError` with stderr on failure). Files live under `media_root()/founder-books/<book id>/`.

- [ ] **Step 1:** Tests: `test_book_html_escapes_and_has_no_prices` (a chapter body with `<script>` is escaped; a product with price 16 → no "16" price, no "£"/"$"; contents lists chapter titles), `test_pdf_needs_chapters_and_cover` (ValidationError), `test_missing_chrome_names_the_setting` (chrome_path to a missing file → ConfigurationError mentioning `chrome_path`), `test_make_pdf_with_fake_chrome` (chrome_path = a tiny script in tmp_path that writes the `--print-to-pdf=` target → `pdf_path` set and file exists), `test_cover_uses_chosen_image_model` (monkeypatch the image provider's `generate_images` → a `file://` or data URL served by a fake downloader; cover_art_path set).
- [ ] **Step 2–4:** FAIL → implement → PASS (file + suite).
- [ ] **Step 5:** Commit `Free books: cover with the image model, PDF with Chrome`.

### Task 4: Shopify publish and signup

**Files:**
- Create: `ai-blog-generator-python-server/services/social_engine/founder/book_shopify.py`
- Test: `test_social_engine_founder_books.py` (a `FakeShopify` that records GraphQL calls by operation and answers them; staged upload POST faked)

**Interfaces:**
- Produces: `async upload_file(sctx, path, *, mime: str, alt: str) -> str` (stagedUploadsCreate → POST → fileCreate → poll `node(id){... on GenericFile{url fileStatus} ... on MediaImage{fileStatus image{url}}}` until READY, poll interval/attempts from settings `file_poll_seconds=2`, `file_poll_attempts=30`; returns `(file_gid, url)`); `async ensure_definitions(sctx) -> str` (metaobject definition `free_book` with fields title, subtitle, blurb (multi-line), cover (file_reference), access storefront PUBLIC_READ; shop metafield definition `custom.free_books` list.metaobject_reference validated to it, storefront PUBLIC_READ; idempotent); `async publish_book(sctx, book_id) -> dict` (refuse if warnings, no pdf or no cover; upload pdf + cover; `metaobjectUpsert` by handle; set `published=1`, ids, urls; then `sync_list`); `async unpublish_book(sctx, book_id) -> dict` (`published=0`; `sync_list`); `async sync_list(sctx) -> None` (metafieldsSet on the shop with the metaobject ids of published books in `sort, created_at` order; empty list allowed); `async signup(sctx, *, email: str, handle: str) -> str` (validate email; published book by handle or `NotFoundError`; `customers(query:"email:...")` → `tagsAdd` + `customerEmailMarketingConsentUpdate(SUBSCRIBED, SINGLE_OPT_IN)` when not already subscribed, else `customerCreate` with tags + consent; tags = settings.tags + `tag_prefix + handle`; returns `pdf_url`).

- [ ] **Step 1:** Tests: `test_publish_creates_definitions_once_and_upserts`, `test_republish_updates_same_entry_and_keeps_order` (two books, sort 1 and 0 → list order follows sort; republish → one metaobjectUpsert per publish with the same handle; list ids not duplicated), `test_publish_refused_with_warnings`, `test_pdf_link_never_sent_to_shopify` (no GraphQL variables contain `pdf_url`), `test_signup_new_and_existing_customers` (new → customerCreate with tags `newsletter, free-book, book-<handle>` and SUBSCRIBED; existing subscribed → tagsAdd only; existing unsubscribed → tagsAdd + consent update; returns pdf_url), `test_signup_refusals` (bad email → ValidationError; unpublished handle → NotFoundError; no customer mutation sent).
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `Free books: publish to Shopify and signup with tags`.

### Task 5: API

**Files:**
- Create: `ai-blog-generator-python-server/routes/social_engine/founder_books.py` (register in `ROUTERS`)
- Test: `test_social_engine_founder_books.py`

**Interfaces:**
- `GET /free-books` → `{books, model_choices, image_models: [{id,label}], notes: [{id, first_line, updated_at}], scripts: [{id, title, status}], settings: {chapters_default, chapters_min, chapters_max, upload_max_mb}}`; each book "settled" like scripts (live job by `correlation_id=book_id`).
- `GET /free-books/{id}` → `{book, ...same lists}`; `POST /free-books` `{title_idea, direction, note_ids, script_ids, model, chapters}` → creates draft + enqueues `founder.book_plan`; `POST /free-books/{id}/plan`, `/write`, `/chapters/{i}/rewrite` `{notes}`, `/edit` `{title, subtitle, blurb, outline, chapters}` (refused while planning/writing; recomputes warnings), `/cover` `{prompt, model_id}`, `/pdf`, `/publish`, `/unpublish`, `/sort` `{order: [ids]}`, `/delete` (unpublishes first if published).
- `POST /free-books/ready` multipart `title, subtitle, blurb, pdf, cover?` → `kind=ready`, `status=ready`, files saved; size over `upload_max_mb` refused.
- `GET /free-books/{id}/file/{kind}` (`pdf`|`cover`) → the file (for the app's preview/download).
- `POST /free-books/signup` `{shop, email, handle, website}` (website = honeypot; non-empty → `{ok: true}` with no work) → per-IP limit from header `x-client-ip` (`signup_per_ip_per_hour`, in-memory) → `{ok, url}`.
- Jobs enqueued with `correlation_id=book_id`, dedupe `founder:book:<id>:<step>`; a second request while one runs → "already being made".

- [ ] **Step 1:** Tests: `test_create_plans_and_refuses_twice`, `test_ready_made_upload_and_size_limit`, `test_edit_refused_while_writing`, `test_signup_route_honeypot_and_rate_limit`, `test_stuck_writing_shows_failed`.
- [ ] **Step 2–4:** FAIL → implement → PASS (file + suite).
- [ ] **Step 5:** Commit `Free books: API`.

### Task 6: App pages and storefront proxy route

**Files:**
- Create: `ai-blog-generator-app/app/routes/app.social.free-books.tsx` (list, "New book" form: title idea, direction, notes multi-select, scripts multi-select, model, chapters; "Add a ready-made PDF" form), `ai-blog-generator-app/app/routes/app.social.free-books.$bookId.tsx` (plan editor: title/subtitle/blurb/outline; "Write chapters" + progress; chapter list with edit and "rewrite with notes"; cover: prompt, image model, "Make cover", preview; "Make PDF", download; warnings; Publish/Unpublish; delete), `ai-blog-generator-app/app/routes/wellness-quiz.free-book.tsx` (proxy action: `authenticate.public.appProxy`, read ≤4 KB JSON `{email, handle, website}`, forward to `/api/social-engine/free-books/signup` with `shop` and client IP, return JSON; GET → 405)
- Modify: `ai-blog-generator-app/app/routes/app.social.tsx` (nav "Free books" after "Founder videos")

- [ ] **Step 1:** Build the pages with the house components (`Card`, `Field`, `Banner`, `Badge`, `ProductPicker` not needed); poll while any book is planning/writing.
- [ ] **Step 2:** Run app checks — Expected: no errors.
- [ ] **Step 3:** Commit `Free books: app pages and storefront signup route`.

### Task 7: Storefront page, import the two guides, docs, ship

**Files:**
- Create: `scripts/storefront/2026-12-10-free-guides/{apply.py, plan.json, free-guides.liquid}` (dry run default; snapshots before/after; upserts `sections/free-guides.liquid` and `templates/page.free-guides.json`; creates/updates page `free-guides` with template suffix `free-guides`; footer menu link "Free guides"; refuses to run if no book is published)
- Create: `scripts/social/2026-12-10-import-ready-books.py` (uploads the two existing PDFs as ready-made books with covers rendered from their first page via `sips`, blurbs from `docs/store/hero-offer-2026-11.md`; dry run default)
- Modify: `docs/social-engine/founder-videos.md` (or new `docs/social-engine/free-books.md`), `README.MD` pointer

- [ ] **Step 1:** Section: loops `shop.metafields.<ns>.<key>.value`; each book: cover image, title, subtitle, blurb, form (email, hidden handle, hidden honeypot `website`, consent line "We'll email you the guide link and occasional Bio Luxe Lab emails. Unsubscribe any time."), `id="book-<handle>"`; script posts JSON to `/apps/wellness-quiz/free-book`, shows the download button on success, error text otherwise.
- [ ] **Step 2:** Final whole-branch review, fix pass, deploy, import the two guides, publish them, run the storefront script dry then `--apply`, fetch `/pages/free-guides` and check the 2 books render; push; GitHub run. Joe does the test signup.
