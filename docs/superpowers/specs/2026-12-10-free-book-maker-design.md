# Free book maker: PDF books from Joe's notes and scripts, given away on the site for an email (design)

## Why
Joe wants to turn his thinking (saved notes, video scripts, later his recorded videos) into short designed
PDF books that bioluxelab.com gives away in return for an email address. Several books; the visitor
chooses which one. Grok Image paints each cover. Success: Joe can go from a few notes to a published,
downloadable book without touching the theme or Shopify admin, and the store learns who wanted which book.

## Goals
1. Make a book in Social Autopilot: title idea + direction, pick sources (notes, scripts), pick the
   text model (local or a Models-page text model such as Grok) and the number of chapters.
2. Plan first, then write: the model proposes title, subtitle, blurb and a chapter outline; Joe edits
   it; then the chapters are written one by one (progress shown). Any chapter can be edited by hand or
   rewritten with Joe's notes.
3. Cover: Grok Image (a Models-page image model, chosen on the page) paints cover art from an editable
   prompt; regenerate until happy. The title and subtitle are typeset over the art in HTML (image models
   garble lettering).
4. PDF: an A4 book rendered from HTML with headless Chrome (the way the existing free PDFs were made):
   cover, contents, chapters, a closing page that links the products the sources featured (no prices)
   and the shop. Brand colours and fonts come from the brand kit. Preview/download in the app.
5. Publish: one button uploads the PDF and cover to Shopify Files and creates/updates a `free_book`
   metaobject entry (title, subtitle, blurb, cover, pdf, sort). Unpublish sets it to draft. The site
   page lists active entries automatically.
6. Site: a "Free guides" page (`/pages/free-guides`) shows every published book with cover, blurb and
   an email box. Submitting signs the visitor up to email marketing with tags `newsletter`,
   `free-book`, `book-<handle>`, and the page then shows that book's download button. Each book has an
   anchor (`#book-<handle>`) so posts can link straight to it.
7. Health-claim wording in any chapter shows as warnings (the existing claim guard), like scripts.

## Non-goals (this round)
- Video transcripts as a source (no videos recorded yet; speech-to-text comes later as another source).
- Emailing the book (option 2/3 rejected: per-book Shopify automations can't be created by API; own email
  sending is a new service). The general welcome series stays as it is.
- Promoting books in social posts (later: posts can link to `#book-<handle>`).

## Anti-goals
- A book that makes medical claims, or names conditions. Compliance rules outrank Joe's notes.
- Anything that changes the live theme beyond the new page, its section and one footer link.
- Country limits or friction on the offer (standing rule: no friction).

## Approaches (Joe picked 1)
1. **Free guides page + instant download (chosen).** Metaobjects drive the page; tags record the choice.
2. Email delivery per book via Shopify Messaging automations: verifies the email, but manual per book.
3. The app sends emails itself: new email service, deliverability work. Not worth it.

## Decided
- Storage: `social_founder_books` (migration v10): id, store_id, handle (slug, unique per store), status
  (`draft` → `planning` → `planned` → `writing` → `written`; `failed` with error), title, subtitle, blurb,
  direction (Joe's brief), note_ids, script_ids, model_choice, chapters_count, outline (list of
  {title, summary}), chapters (list of {title, body}), progress (chapters done), cover_prompt,
  cover_model_id, cover_path, pdf_path, published (bool), metaobject_id, pdf_url, cover_url, warnings,
  error, timestamps.
- Text model calls reuse the script studio's one-model router (`router_for`), `model_timeout_seconds`,
  `structured()` with one repair round. Jobs on the `llm` lane: `founder.book_plan`, `founder.book_write`
  (writes the chapters one at a time, saving each, so a crash keeps finished chapters), and
  `founder.book_chapter` (rewrite one). Same "writing without a live job → failed" self-heal as scripts.
- Cover job `founder.book_cover` on the default lane, using the existing Models-page image call path
  (`get_image_provider`), saved under the media root.
- PDF job `founder.book_pdf`: render HTML (Jinja-free f-string/template in a module; text escaped),
  Chrome binary path from settings, output under the media root; refuse if chapters or cover missing.
- Publish/unpublish: Shopify Admin GraphQL (staged upload + `fileCreate`, poll until READY;
  `metaobjectDefinitionCreate` once with storefront PUBLIC_READ and the publishable capability;
  `metaobjectUpsert` by handle; status ACTIVE/DRAFT). Scopes already granted (write_files,
  write_metaobjects, write_metaobject_definitions).
- Theme: one storefront script (dry run default, snapshots before/after, like the two-markets script)
  adds `sections/free-guides.liquid`, `templates/page.free-guides.json`, creates the page and a footer
  menu link. The section loops `shop.metaobjects.free_book.values` sorted by `sort`; each book has its own
  `{% form 'customer' %}` with the tags above; a small script remembers which book was submitted
  (sessionStorage) and, on `?customer_posted=true`, reveals that book's download link.
- Settings (`founder_books`): chapters_default 6, chapters_min 3, chapters_max 12, chapter_words 900,
  chrome_path, metaobject_type `free_book`, page_handle `free-guides`, tag_prefix `book-`.
- App: a "Free books" page under Social Autopilot (nav entry next to Founder videos): list of books with
  status/published badge; a book page with the plan form, outline editor, chapter list (edit/rewrite),
  cover (prompt, image model select, regenerate, preview), "Make PDF", download, Publish/Unpublish.

## Calls made after the builder check (mine, for Joe to check)
- **Signups go through the app's storefront proxy, not Shopify's customer form.** Shopify's form skips
  tags for an email that is already a customer (buyers, current subscribers, a second book), clashes
  with the footer signup on the same page, and may detour through a captcha page. Instead each book's
  email box posts to `/apps/wellness-quiz/free-book` (the app's one proxy, shared). That route checks
  Shopify's proxy signature, then the backend creates or finds the customer, sets email marketing
  consent (single opt-in, the same as the footer form), adds the tags `newsletter`, `free-book`,
  `book-<handle>`, and returns the PDF link. Every choice is recorded, existing customers included. The
  link is not in the page HTML (still a public file once someone has it, which is fine under the
  no-friction rule). Abuse guard: a hidden honeypot field and a per-IP limit (settings). `write_customers`
  is already granted.
- **Publish is blocked while health-claim warnings remain** (a book goes public with one button; the
  anti-goal says no medical claims). Edit or rewrite the flagged wording, and the warnings clear.
- Book signups set marketing consent, so the existing welcome series (if switched on) also sends them
  its emails. That stays as it is.
- The theme script runs only once a book is published, so the page never goes live empty.

## Joe's answers (10 Dec)
- **Both existing guides go on the page too** (7-Night Wind-Down Plan, 30-Day Routine Tracker). So a
  book can also be **ready-made**: upload a PDF (and a cover image, or make one with Grok) instead of
  having it written. Those two are imported that way at launch, so the page opens with 3 books.
- **Joe does the live test signup himself.** Nothing in the build submits the live form.

## Calls made while checking feasibility
- The storefront proxy (`/apps/wellness-quiz`) answers in production, and the app can read customers.
- The page order and the published set come from one shop metafield, `custom.free_books`
  (list of `free_book` metaobject references), rewritten on every publish/unpublish in the app's
  order. The metaobject has no publishable status, and the PDF link is kept in the app's database
  only (not in the metaobject), so it never reaches the page HTML or the Storefront API.
- The site's cover image is the book's real cover page (Grok art + typeset title), captured with
  headless Chrome, so the page and the PDF match. A ready-made book uses its uploaded cover image.

## Left to the builder
Exact layout of the book pages and the PDF typography; prompt wording; how the cover prompt is drafted
(from title, blurb and brand); the closing page copy (must link the shop and use no prices).
