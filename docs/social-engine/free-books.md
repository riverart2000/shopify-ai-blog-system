# Free books (added 10 December 2026)

Social Autopilot → **Free books** turns Joe's saved notes and founder scripts into short PDF books and
gives them away on **bioluxelab.com/pages/free-guides** in return for an email address. Visitors pick
the book they want. Design: `docs/superpowers/specs/2026-12-10-free-book-maker-design.md`.

## Making a book

1. **New book**: a title idea, what it should cover, which notes and scripts feed it, the writing model
   (local or a Models-page text model such as Grok) and the number of chapters. The model proposes a
   title, subtitle, blurb and chapter outline (`founder.book_plan`, llm lane).
2. **Edit the outline**, then **Write the chapters** (`founder.book_write`). Chapters are saved one by one,
   so a stop part-way carries on from the first unwritten chapter. **Rewrite** redoes one chapter with
   your notes (`founder.book_chapter`). "Plan again" clears the chapters.
3. **Cover**: the image model (Grok Image first) paints the artwork; the title is typeset on top by the
   page, because image models garble lettering. Press again for a new picture.
4. **Make PDF**: headless Chrome prints the book (cover, contents, chapters, "What I use" with product
   links, no prices) in the brand colours and fonts, and screenshots the cover for the site.
5. **Publish**: blocked while health-claim warnings remain (edit the wording and they clear). A written
   book's PDF is remade first so the latest edits ship. The PDF and cover go to Shopify Files; the
   book becomes a `free_book` metaobject (title, subtitle, blurb, cover) and joins the shop metafield
   `custom.free_books`, which sets the page order. **Unpublish** takes it off the page.

**Ready-made books**: upload a finished PDF (and a cover image, or press Make cover for a Grok one). The
7-Night Wind-Down Plan and the 30-Day Routine Tracker were added this way
(`scripts/social/2026-12-10-import-ready-books.py`).

## The signup

Each book on the page has its own email box. It posts to `/apps/wellness-quiz/free-book` (the app's
storefront proxy; Shopify signs the request). The backend finds or creates the customer, adds the tags
`newsletter`, `free-book` and `book-<handle>`, sets email marketing consent (single opt-in, like the
footer form) when not already subscribed, and returns the PDF link, which the page shows as a download
button. The PDF link is never in the page HTML or the metaobject. Spam guards: a hidden honeypot field
and a shop-wide ceiling (`signup_per_hour`, kept in memory, so it resets on restart; Shopify's proxy, Cloudflare and Caddy deliver no visitor address, checked live on 10 Dec). Subscribers also
receive the welcome series if it is switched on in Shopify Messaging.

## The storefront page

`scripts/storefront/2026-12-10-free-guides/apply.py` (dry run by default, `--apply`; refuses until a
book is published) installs `sections/free-guides.liquid`, `templates/page.free-guides.json` (the
shop's page layout plus the section), the `free-guides` page and a "Free guides" link in the
footer-story menu. Snapshots go to `themes/live-snapshots/2026-12-10-free-guides-before/` and `-after/`.
Publishing, unpublishing and reordering books need no theme change.

## Settings (`founder_books` in Social Autopilot settings)

| Setting | Default | What it does |
|---|---|---|
| `chapters_default` / `chapters_min` / `chapters_max` | 6 / 3 / 12 | Chapters offered for a new book |
| `chapter_words` | 900 | Rough length of each chapter |
| `book_max_tokens` | 8192 | Longest model reply |
| `chrome_path`, `chrome_timeout_seconds` | Google Chrome, 120 | Renders the PDF and the cover |
| `cover_model_id` | "" | Image model for covers when none is picked (empty = first active) |
| `cover_width_px` / `cover_height_px` | 1240 / 1754 | Site cover image size (A4 shape) |
| `metaobject_type`, `list_namespace`, `list_key` | free_book, custom, free_books | Shopify names the page reads |
| `tags`, `tag_prefix` | newsletter, free-book / book- | Customer tags on signup |
| `page_handle` | free-guides | The storefront page |
| `upload_max_mb` | 40 | Largest ready-made PDF or cover upload |
| `file_poll_seconds`, `file_poll_attempts` | 2, 30 | Waiting for Shopify to process an upload |
| `signup_per_hour` | 100 | Signups allowed per hour across the shop (no visitor address reaches the app, so there is no per-visitor limit) |

## Code

- Storage: `db/social_engine/founder_books.py` (`social_founder_books`, migration v10).
- Writing: `services/social_engine/founder/books.py`; cover, HTML and PDF: `book_render.py`;
  Shopify files, metaobjects and signup: `book_shopify.py`.
- API: `routes/social_engine/founder_books.py`. Jobs in `pipeline/handlers.py`.
- App: `app.social.free-books._index.tsx`, `app.social.free-books.$bookId.tsx`,
  `app.social.book-file.$bookId.$kind.tsx` (signed file links), `wellness-quiz_.free-book.tsx` (proxy).
- Tests: `test_social_engine_founder_books.py`.
