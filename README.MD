# Shopify AI Blog System

This repository contains three active applications:

1. `ai-blog-generator-python-server` — the Python backend that manages store configuration, AI model routing, blog generation workflows, scheduling, review, Shopify publishing, SEO Growth, landing pages and Social Autopilot (the Social Engine).
2. `ai-blog-generator-app` — the embedded Shopify React app: the control panel for everything the backend and the Task Agent do, plus a theme app extension for product-page blog links, the wellness quiz and reviews.
3. `task-agent` — a separate service with its own database that runs web, email and event-promotion jobs with the local model. See `TASK-AGENT.md`.

The embedded app also includes a native-storefront **Wellness Quiz & Routine Builder**. Its Shopify theme block renders and scores four questions without an iframe or an LLM request, then uses a cached catalogue prepared by the Python backend to recommend a three-step routine. Consent-aware anonymous quiz events are included in Customer Intelligence.

The Shopify admin also includes a modular **SEO Growth** control centre. It runs Shopify content and merchant-data audits immediately, optionally combines them with read-only Google Search Console query/page data and existing GA4/Shopify landing-page behaviour, and produces a scored workflow queue without automatically rewriting pages or creating redirects. Audits run in the background with progress polling, exact terminal errors and no hidden retries. A human-controlled backlink prospect tracker deliberately avoids automatic reciprocal link schemes.

The authoritative backend in this repository is the Python server. The embedded app does not generate or publish anything itself: it calls the Python server (and the Task Agent) from its server-side routes.

This file is written for coding agents. It is intended to answer three questions quickly:

1. What are the moving parts?
2. Where does each behavior live?
3. Where should an edit start for a given bug or feature?

## Repo Layout

`ai-blog-generator-python-server/`
- FastAPI application and scheduled-job worker.
- Owns store login, store settings, model registry, prompt registry, manual generation UI, scheduled publishing, quality checks, and Shopify Admin API publishing.

`ai-blog-generator-app/`
- Embedded Shopify app built with React Router.
- Owns Shopify app auth, Prisma session storage, per-shop “studio” settings, direct blog publish flow, and the theme app extension that renders “related guide” content on product pages.

`task-agent/`
- The Task Agent service (FastAPI + worker, own SQLite DB, `uv` project). Runs live from this checkout as its own launch agent. Guide: `TASK-AGENT.md`, `task-agent/README.md`, `task-agent/API.md`.

`scripts/m5/`
- Production deploy, snapshot and launch-agent helpers for the M5. `SERVER_README.md` explains production.

`docs/`
- Feature guides. Social Autopilot: `docs/social-engine.md` and `docs/social-engine/` (brands, Postiz, listings, founder videos, free books). Store work: `docs/store/`.

`themes/`
- Downloaded copies of the shop's Shopify themes (see `themes/README.md`).

## System Overview

The repo supports two operator-facing workflows:

1. Python server workflow
- A store logs into the Python server UI.
- The store manages AI text/image providers, prompts, Shopify credentials, social settings, and scheduled jobs.
- A user generates a draft, reviews local quality checks, then publishes the article to Shopify.
- Scheduled jobs use the same publish pipeline without the browser.

2. Shopify React app workflow
- A merchant opens the embedded Shopify app in the Shopify admin.
- The app loads store context from Shopify, sends the prompt to the Python backend, shows the draft for editing and publishes through the backend.
- A published post can be linked to a Shopify product through metafields; a theme app extension block reads them and renders a “Related product guide” card on product pages.
- The same app is the control panel for Social Autopilot, SEO Growth, landing pages, reviews, the wellness quiz and the Task Agent.

Shopify is the system of record for blog articles and product-page guide links.

## Python Server: What It Owns

### Entry Point

Start here for server assembly:

- `ai-blog-generator-python-server/main.py`

Responsibilities:

- Loads `.env` from either the server directory or workspace root.
- Loads `config.json` through `config.load_config()`.
- Initializes logging.
- Initializes SQLite via `db.init_db()`.
- Builds the FastAPI app and mounts route modules.
- Sets up session middleware, auth middleware, security headers, and rate limiting.

### Main Route Modules

`routes/auth.py`
- Store and admin login/logout.
- First login sets the password if none exists.

`routes/generate.py`
- Browser-facing generate/preview/publish flow.
- `POST /generate` builds a draft and preview page.
- `POST /publish` runs quality checks, composites images, and publishes to Shopify.

`routes/setup.py`
- Admin store management.
- Store-level AI model, prompt, Shopify, logo, sharing, and password settings.
- Also exposes the “Install / Open Shopify React App” link in Setup.

`routes/api.py`
- Utility endpoints for blogs and products.
- History page, live Shopify post scan, and delete-low-quality-post flow.
- Exposes async, non-blocking background queue tasks to generate product blogs and verify corresponding description sync tags.

`routes/app.product-blogs-api.tsx`
- Dedicated Resource Route inside the Shopify App.
- Handles App Bridge-authenticated raw JSON actions (`generate`, `status`, `ensure-description`) securely without returning HTML.

`routes/scheduler_routes.py`
- CRUD UI for scheduled publishing jobs.

`routes/intelligence.py`
- Customer Intelligence dashboard, manual analysis, GA4 read-only credentials, automation, and recommendation controls.

`routes/wellness_quiz_api.py`
- Product catalogue sync, public quiz bootstrap, anonymous event collection, and quiz reporting.

`routes/seo_growth_api.py`
- Authenticated embedded-app API for SEO settings, background audits, opportunity workflow and backlink prospects.

`routes/landing_pages.py`
- Landing-page wizard API: product fetch, Grok creative prompts, images, videos and publishing a Shopify page. Logic lives in `services/landing_pages/`. Every route needs the backend API key except the public RSS feed.

`routes/social_engine/`
- Social Autopilot API (campaigns, promotions, posts, channels, listings, brands, Postiz webhook). Logic lives in `services/social_engine/`, data access in `db/social_engine/`, one settings file per extra brand in `brands/`. The worker runs inside the scheduler process. Start with `docs/social-engine.md`.

`routes/reviews_api.py`
- Customer reviews: public submit/list for the storefront block, moderation and export for the app.

Auth: every `/api/*` route checks the backend API key itself (`_verify_backend_api_key`); the session middleware does not cover `/api/`.

### Service Layer

`services/llm_service.py`
- Chooses active text models by store.
- Supports failover across providers.
- Returns normalized blog payloads.

`services/image_service.py`
- Chooses active image models by store.
- Generates photo and infographic assets.
- Soft-fails to `[]` so publishing can continue without images.

`services/intelligence_service.py`
- Collects aggregate Shopify funnel, acquisition, landing-page, sales, catalogue, content, and policy signals.
- Applies sample-size thresholds before creating evidence-backed recommendations.
- Uses the store's existing Grok text model to rank verified findings and write the management summary; Grok is not given customer identifiers and cannot introduce metrics.

`services/ga4_service.py`
- Optional read-only GA4 Data API connector for aggregate channel, device, and landing-page reports.
- Uses a GA4 property ID and service account saved from the Intelligence page.

`services/seo_growth/`
- Modular SEO subsystem: `search_console.py` is the read-only Google adapter, `shopify_audit.py` inspects live product/article data, `opportunities.py` contains deterministic evidence rules, and `orchestrator.py` owns progress, final failures and scheduled weekly runs.
- `managed_content.py` contains narrow signatures for HTML historically created by this app. `repair.py` provides dry-run, approval, backup, exact progress/error reporting, rate-limited Shopify updates and rollback. Only explicitly allow-listed deterministic rules can run automatically.
- Search Console credentials may be stored separately or reuse the read-only GA4 service account after that account is granted access to the exact Search Console property.
- SEO opportunities are stored as a complete paginated queue; repeated app-owned findings are grouped so they cannot hide other categories behind a display cap.
- No SEO audit or repair retries automatically after failure. Content changes require a reviewed preview unless the merchant explicitly enables the allow-listed weekly safe-repair option; redirects and backlinks are never changed automatically.

### Reusable Backfill Command

Use the checked-in command when existing Shopify articles need featured images backfilled:

`cd ai-blog-generator-python-server && set -a && source ../.env && set +a && ../.venv/bin/python backfill_article_images.py --store-id store_1 --dry-run`

Common options:

- `--limit 10` to process only the first 10 missing articles.
- `--article-id 123456789` to target a specific missing article.
- `--verbose` to print each candidate or update as it runs.

The command reads active image model config from the SQLite DB and can use provider tokens from environment variables such as `REPLICATE_API_TOKEN`.

`services/logo_service.py`
- Composites logos and overlays onto generated or product images.
- Used heavily in preview/publish image handling.

`services/quality_service.py`
- Local deterministic quality gate.
- Scores drafts for title/excerpt depth, headings, CTA, filler, and internal duplication.
- Used by both manual publish and scheduler publish.

`services/publish_service.py`
- Shared scheduled-publish pipeline.
- Used by `scheduler.py`.
- Mirrors the manual publish path but without UI.

### Shopify API Integration

`shopify_client.py` is the main Shopify integration boundary for the Python server.

It owns:

- access token fetch and cache
- blog fetch
- product fetch
- article publish
- article delete
- product-image lookup
- shared product-guide metafield writes

Important implementation facts:

- Storefront product handles must be resolved through `/products.json?handle=...`; Shopify’s `/products/{id}.json` expects a numeric ID.
- Published product blogs can write shared merchant-owned metafields under `custom.ai_blog_related_guide_*`.
- The Python publisher does not own the Shopify app namespace. It writes shared `custom` metafields so the React app’s storefront block can render links regardless of which publisher created the post.

### Database Model

SQLite is initialized in:

- `db/base.py`

Core logical tables:

- `stores` — one row per managed Shopify store.
- `store_settings` — arbitrary per-store key/value settings.
- `models` — active AI providers and credentials per store.
- `prompts` — reusable prompt templates.
- `access_tokens` — cached Shopify access tokens.
- `generations` — publish history and text content used for duplicate checks.
- `generation_errors` — provider/runtime errors.
- `scheduled_jobs` — cron-like jobs, including `is_product_blog`.
- `intelligence_runs` — historical aggregate analysis snapshots.
- `intelligence_recommendations` — evidence, action, confidence, impact, effort, and lifecycle state for each finding.
- `seo_growth_runs` — background audit stage, progress, summary and exact final error.
- `seo_growth_opportunities` — stable evidence keys, source metrics, affected URLs and merchant workflow state.
- `seo_backlink_prospects` — human-reviewed outreach and acquired-link records.

Behavior-specific DB modules:

- `db/stores.py`
- `db/models.py`
- `db/prompts.py`
- `db/generations.py`
- `db/scheduled_jobs.py`
- `db/intelligence.py`

### Scheduling

`scheduler.py`
- Standalone async poller.
- Loads the same DB.
- Pulls due jobs every 60 seconds.
- Calls `services.publish_service.run()`.
- For product-blog jobs, it picks a random Shopify product before publishing.
- Checks every 15 minutes for stores whose 24-hour customer-intelligence refresh is due.

This file is the right starting point for scheduler bugs, missed runs, or cron behavior issues.

## Shopify React App: What It Owns

### Entry Points

Start here:

- `ai-blog-generator-app/app/shopify.server.ts`
- `ai-blog-generator-app/app/routes/app._index.tsx`

`app/shopify.server.ts`
- Configures the embedded Shopify app.
- Uses Prisma session storage.
- Exposes `authenticate`, `login`, webhook helpers, and session storage.

`app/routes/app._index.tsx`
- Blog Generator: loads Shopify shop context, asks the Python backend for a draft, lets the merchant edit it, then publishes through the backend.
- Optionally links the post to a selected product.

Other route groups: `app.social.*` (Social Autopilot), `app.agent.*` (Task Agent), `app.landing-pages*`, `app.seo-growth`, `app.intelligence`, `app.product-blogs`, `app.schedule`, `app.models`, `app.prompts`, `app.settings`, `app.reviews`, `app.wellness-quiz`. Storefront-facing routes without admin auth: `reviews-public`, `wellness-quiz-public`, `wellness-quiz` (app proxy), `wellness-quiz_.free-book` (free book signup, same proxy), and `webhooks.*`.

### Server Helpers

`app/lib/backend.server.ts`
- The one client for the Python backend's `/api/*` routes: base URL, API key, timeouts and readable error text. Every route uses `backendFetch` / `backendRequest` from here; do not write another fetch wrapper.
- The default backend base URL is `http://127.0.0.1:4000`, which matches the Python server’s port in `ai-blog-generator-python-server/config.json`.
- If generation integration is failing, inspect this boundary first.

`app/lib/social-engine.server.ts`, `app/lib/task-agent.server.ts`
- Clients for the Social Engine routes and for the Task Agent, with their response types in `social-engine.types.ts` and `task-agent.types.ts`.

`app/lib/blog-studio.server.ts`
- Loads blogs, products and shop details from Shopify for the pages that need them (`loadShopifyStudioContext`).

### Theme App Extension

Extension root:

- `ai-blog-generator-app/extensions/product-related-guide/`

Important file:

- `blocks/related-product-guide.liquid`

Behavior:

- Reads app-owned guide metafields from `$app.related_guide_*` when they exist.
- Falls back to shared merchant-owned `custom.ai_blog_related_guide_*` metafields.
- Renders a guide card on product templates.

Why the fallback exists:

- The Python server writes the shared `custom` metafields. It cannot write the app-owned `$app` ones.
- Older posts published by the app itself wrote `$app` metafields; nothing writes them any more, but the block still reads them first.

## How The Two Apps Fit Together

### Shared publishing model

The Python server publishes blog articles to Shopify blogs; the Shopify React app asks it to.

### Shared product-guide link model

A published post can be linked back to a product page.

Shared merchant-owned keys (written by the Python server):

- `custom.ai_blog_related_guide_title`
- `custom.ai_blog_related_guide_url`
- `custom.ai_blog_related_guide_excerpt`

App-owned keys (legacy, read only):

- `$app.related_guide_title`
- `$app.related_guide_url`
- `$app.related_guide_excerpt`

If you are debugging “blog link not appearing on product page”, inspect these three places together:

1. `ai-blog-generator-python-server/shopify_client.py`
2. `ai-blog-generator-app/app/routes/app._index.tsx`
3. `ai-blog-generator-app/extensions/product-related-guide/blocks/related-product-guide.liquid`

## High-Value Starting Points By Task

If the task is about login or setup UI:
- Python server: `routes/auth.py`, `routes/setup.py`, `templates/setup.html`
- React app: `app/shopify.server.ts`, auth routes, `shopify.app.toml`

If the task is about draft generation quality:
- Python server: `services/llm_service.py`, `services/quality_service.py`, provider modules

If the task is about image behavior:
- Python server: `services/image_service.py`, `services/logo_service.py`, `services/image_optimizer.py` (which runs real-time WebP optimization, compression, and resolution downscaling on all uploaded assets), `shopify_client.py`
- React app: `app/routes/app._index.tsx`

If the task is about Shopify publish behavior:
- Python server: `routes/generate.py`, `services/publish_service.py`, `shopify_client.py`
- React app: `app/routes/app._index.tsx`, `app/lib/backend.server.ts`

If the task is about schedule behavior:
- `scheduler.py`
- `routes/scheduler_routes.py`
- `db/scheduled_jobs.py`

If the task is about live-store cleanup or deletion:
- `routes/api.py`
- `shopify_client.py`
- `templates/history.html`

If the task is about the product-page blog block:
- `extensions/product-related-guide/blocks/related-product-guide.liquid`
- `shopify_client.py`

## Commands Agents Will Use Often

Python server:

```bash
cd ai-blog-generator-python-server
../.venv/bin/python -m pytest -q
```

Task Agent tests:

```bash
cd task-agent
uv run pytest -q
```

Scheduler:

```bash
cd ai-blog-generator-python-server
../.venv/bin/python scheduler.py
```

Shopify app typecheck:

```bash
cd ai-blog-generator-app
npm run typecheck && npm run lint && npm test
```

Shopify app dev:

```bash
cd ai-blog-generator-app
shopify app dev
```

## Current Gotchas

1. Product handles are not numeric product IDs. Resolve by handle first.
2. Manual publish and scheduled publish should stay aligned through the shared quality gate.
3. The Shopify app’s generation helper and the Python backend contract are a critical integration seam. Verify it before changing generation behavior.
4. Production runs from its own copy (`.runtime/m5/release`); editing this checkout changes nothing live until `scripts/m5/deploy-release.py --deploy`. The Task Agent is the exception: it runs from this checkout.
