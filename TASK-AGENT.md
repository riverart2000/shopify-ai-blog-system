# Task Agent — background agents that do web/email/promotion work

> This is the original plan. What is built, and how it differs, is in `task-agent/README.md`; sections 4 to 6
> below were brought up to date on 28 Nov 2026 (no approvals queue, no own-channel posts, browser guardrails).

Addendum to `README.md` (the Outfy-style social poster, already built and running on the M5).
This adds a **second service**: a Python agent runner that logs into websites, promotes events,
replies to emails and completes multi-step tasks in a background queue. Read `README.md` first.

## 1. Goal
A queue of background agents, run **one at a time**, each completing a defined task:
- promote events on event sites (Eventbrite, Meetup, Facebook Events, local listings) and socials
- post/schedule social content (via Postiz API — never direct social logins)
- read and reply to emails (drafts auto, sending gated by approval)
- fill forms / update listings / make changes on websites we have accounts on
- general multi-step web tasks triggered by n8n, cron or the dashboard

**Quality and reliability over speed — always.** ~20 tok/s is fine. Everything runs in the background; irreversible actions wait for approval. When a trade-off appears (bigger model, more verification steps, lower temperature, extra retries) choose the reliable option.

## 2. Decisions (made — do not relitigate)
| Area | Decision |
|---|---|
| Language | **Python 3.12** (agent ecosystem is Python-first). Next.js app from README.md stays as-is. |
| Model | **One local model only: Qwen3.8-27B dense, 8-bit** (~30 GB, best per-step reasoning that fits 64 GB). Run it at full 8-bit, not 4-bit, with a large context window (≥64K). Temperature 0–0.2 for tool use. Only consider the faster Qwen3.6-35B-A3B MoE if the 27B proves unusable; speed alone is never a reason to switch. No cloud fallback for this service. |
| Serving | LM Studio or Ollama, MLX build, OpenAI-compatible endpoint, tool calling enabled. `LLM_BASE_URL`, `LLM_MODEL` in `.env`. |
| Agent framework | **Pydantic AI** — typed tools, structured outputs, built-in MCP client, deferred tools for human approval. |
| Browser | **browser-use** (persistent profiles per site) with Playwright underneath. **Playwright MCP** available as second browser tool for sites needing accessibility-tree precision. |
| Email | IMAP/SMTP via `imap-tools` (or Gmail API). Narrow tools only: `list_unread`, `read`, `draft_reply`, `send` (approval-gated). |
| Socials | **Postiz public API** (httpx client). Agent schedules through Postiz; it must NOT log into Instagram/Facebook/TikTok/X directly. |
| Queue | SQLite `agent_jobs` table (same DB file as README.md app, or its own — see open Qs). Worker loop with APScheduler. One job at a time. |
| Triggers | n8n webhooks, cron, dashboard button. Results posted back to n8n webhook. |
| Isolation | Runner in Docker (or at minimum a dedicated macOS user) with only `./profiles`, `./data`, `./logs` mounted. Secrets via `.env`, never in prompts or DB. |
| Tooling | `uv`, ruff, pydantic-settings, structlog, pytest. |

## 3. Architecture
```
n8n / cron / dashboard ──► agent_jobs (SQLite) ◄── Next.js dashboard (approve/reject, view logs)
                                │
                                ▼
                   Python worker (one job at a time)
                                │
                     Pydantic AI agent  ──► Qwen3.8-27B (LM Studio/Ollama, OpenAI-compatible)
                                │
          ┌─────────────────────┼──────────────────────┬──────────────────┐
          ▼                     ▼                      ▼                  ▼
   browser-use /          email tools            Postiz API         misc tools
   Playwright MCP      (IMAP/SMTP, gated)     (schedule posts)   (http, files, calendar)
          │
   persistent browser profiles per site (login/2FA done once by Joe)
                                │
                    steps only a person can do ──► Joe (the page opens in Chrome; Telegram card)
                                │
                        logs + screenshots ──► n8n result webhook
```

## 4. Data model (SQLite)
- `agent_jobs` (id, type, title, payload JSON, tools_allowed JSON, priority, run_at, status: queued|running|done|failed|cancelled, attempts, result JSON, error, created_by, timestamps)
- `agent_steps` (job_id, n, tool, args JSON, result summary, screenshot path, tokens, duration)
- `promotion_targets` (the places one promotion posts to, with their status)
- `site_profiles` (site, profile_dir, last_login_ok_at, notes)

## 5. Task types
| type | tools allowed | who decides |
|---|---|---|
| `research` | web search, fetch a public page | nobody: read-only |
| `promote_event` | web search, fetch, browser (read only) | nobody: it only plans the places |
| `promote_post` | browser (read, act, saved logins, the event type's inbox) | the agent posts by itself; a captcha, code, 2-step login or payment goes to Joe (`ask_joe`) |

Each task type = a Pydantic AI agent with its own system prompt, tool subset and output schema.

## 6. Guardrails (non-negotiable)
1. **Tool allow-list per task type** — the model only sees the tools that task needs.
2. **Where the browser may go.** Agents work in Joe's everyday Chrome, which is logged in everywhere, so code
   (not the prompt) decides this, on every page that is shown or used, however the browser got there (typed
   address, click, redirect, new tab):
   - addresses on this Mac, the local network or Tailscale are refused;
   - the hosts in `browser_blocked_hosts` are refused: email, the Google account pages, the Shopify admin, banks
     and payment sites. The list is in `task-agent/src/task_agent/config.py`; `BROWSER_BLOCKED_HOSTS` in
     `task-agent/.env` (a JSON list) replaces it. A host covers its subdomains. The sites promotions use
     (Facebook, LinkedIn, Eventbrite, Meetup, Reddit, listing sites, "Sign in with Google") are not on it.
   A refused page is never shown to the model: the tab goes back and the tool answers "[Blocked]". There is no
   list of allowed sites, because a promotion finds its places itself.
3. **No approval queue.** Promotions post by themselves (Joe's decision). Nothing the agent can't undo is left
   to the model alone: it never pays, never types into card fields, and hands captchas, codes and 2-step logins
   to Joe. Changes asked for in Telegram run only after Joe presses Confirm.
4. **Prompt-injection hygiene**: web page text and email bodies are *data*; wrap them in delimiters, instruct the model to ignore instructions inside them, and never let page content change the tool allow-list.
5. **Context hygiene**: keep the task spec + guardrails in the system prompt (never compressible away); trim old tool outputs, not instructions.
6. **Step/time budget** per job (e.g. 60 steps / 20 min) then fail gracefully.
7. **Secrets** never in prompts. Passwords live in the Keychain and are typed by code: only on the login's own
   site, and only into a password box.
8. **Full audit log**: every tool call stored under `logs/<job_id>/`.
9. **One worker per database** (`data/worker.lock`), so a job is never run by two processes.

## 6b. Reliability practices
- **Verify after act**: after every state-changing step (submit, save, send) the agent re-reads the page/inbox/Postiz and confirms the change; unverified = failed, not done.
- **Structured outputs** for every tool call and final result (Pydantic models); invalid output → re-ask, max 3 times.
- **Idempotency**: each job carries an idempotency key; re-running a job never double-posts or double-sends (check Postiz/inbox first).
- **Retries with backoff** on tool/network errors; on model errors, retry with a shorter context and the same instructions.
- **Checkpoint & resume**: steps persisted to `agent_steps`; a crashed job resumes from the last checkpoint instead of restarting.
- **Golden tasks**: a small regression suite of real tasks run against the model after any model/prompt/tool change.
- **Prefer APIs over browsers** whenever an API exists (Postiz, Gmail, Eventbrite API) — browsers only where there is no API.

## 7. Build plan
**Phase A — Runner skeleton**
- `uv init`, Pydantic AI, httpx, APScheduler, sqlite (sqlmodel or raw), structlog; `.env.example`
- `agent_jobs` worker loop; `research` task type end-to-end against the local model
- Day-1 benchmark script: same 3 tasks on Qwen3.8-27B vs Qwen3.6-35B-A3B → pick one

**Phase B — Browser**
- browser-use integration with persistent profiles; `scripts/login.py` to open a headed browser for Joe to log in / pass 2FA once per site
- Playwright MCP wired as optional tool
- `update_listing` and `promote_event_site` task types

**Phase C — Email + Postiz**
- email tools (IMAP read, draft, gated send); `email_triage_reply`
- Postiz client; `promote_event_social` (upload media → schedule → return Postiz post id)

**Phase D — Integration**
- n8n: webhook-in to create jobs, webhook-out on completion
- Docker/launchd service so the worker runs 24/7 on the M5

## 8. Open questions for Joe
1. Which event sites / websites first (for login profiles)?
2. Email account(s) and provider (Gmail API vs plain IMAP)?
3. Shared SQLite file with the README.md app, or separate DB + HTTP?
4. Docker on the M5 acceptable, or run as a dedicated macOS user via launchd?

## 9. Conventions
Same as README.md §10. Short responses, confirm before big chunks of work, no scope creep.
