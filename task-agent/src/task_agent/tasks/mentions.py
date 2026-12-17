"""`find_mentions`: once a day, find a few places that could feature Bio Luxe Lab products (journalist requests from
the HARO and SourceBottle digests in the info@ inbox, #journorequest posts on Bluesky, gift guides and "best X"
roundups found by search), pick products from the whole catalogue and draft a short pitch for each. Also reads
replies to earlier pitches. Nothing is sent here: code checks every pitch, the finish hook stores it, and Joe
sends or skips each one from its Telegram card (telegram/notify.py).

The model never writes links, the signature or the opt-out line (task_agent.mentions.compose adds them), and
never quotes a figure that isn't a chosen product's price in that market. Settings: config/mentions.json.
Design: docs/superpowers/specs/2026-12-17-mentions-and-deal-sites-design.md
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
import structlog
from pydantic import BaseModel, Field, model_validator
from pydantic_ai import Agent, ModelRetry, RunContext, Tool

from task_agent import mentions
from task_agent.mentions import MentionsConfig, MentionStore, domain_of
from task_agent.social import SocialClient, SocialError
from task_agent.tasks.affiliate import figures
from task_agent.tasks.base import Finish, JobDeps, TaskSpec
from task_agent.tasks.research import normalize_url, web_search
from task_agent.tools import web

log = structlog.get_logger(__name__)

CURRENCY = {"GB": "GBP", "US": "USD"}
SIGN = {"GBP": "£", "USD": "$"}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# A digest's requests are separated by a rule line (----, ====, ____, ****) or start with a number ("12) ", "12. ").
_RULE = re.compile(r"\n\s*[-_=*]{3,}\s*\n")
_NUMBERED = re.compile(r"\n(?=\s*\d{1,3}[).]\s)")
_REVIEWS = re.compile(
    r"\d[\d.,]*\s*(?:\+\s*)?(?:out of \d+\s*)?(?:stars?|reviews?|ratings?)\b|\brat(?:ed|ing)\s+\d", re.IGNORECASE
)
_LINK = re.compile(r"https?://|www\.", re.IGNORECASE)


# ── shapes ──────────────────────────────────────────────────────────────────


class MentionsPayload(BaseModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class PitchDraft(BaseModel):
    source: Literal["request", "guide"]
    request_key: str = Field("", description="The key of the request you answer (empty for a guide)")
    place_name: str = Field(max_length=120, description="The publication, site or writer")
    place_url: str = Field(pattern=r"^https?://", description="The request's page, or the guide's page")
    contact_email: str = Field("", description="The address the request or the site gives for pitches")
    answer_url: str = Field("", description="A page where the answer is pasted, when the service takes no email")
    contact_source_url: str = Field("", description="The page you read that shows contact_email (if not the request)")
    market: Literal["GB", "US"] = Field(description="GB for a UK outlet, US for a US one: sets the price currency")
    product_ids: list[str] = Field(min_length=1, max_length=3)
    subject: str = Field(min_length=3, max_length=120)
    body: str = Field(min_length=20, max_length=2000, description="Plain text; no links, signature or opt-out")
    why: str = Field(max_length=300, description="Why this place and these products fit")

    @model_validator(mode="after")
    def _one_way_to_answer(self) -> PitchDraft:
        if bool(self.contact_email) == bool(self.answer_url):
            raise ValueError("give exactly one of contact_email (an address) or answer_url (the service's page)")
        if self.contact_email and not EMAIL.fullmatch(self.contact_email):
            raise ValueError(f"{self.contact_email!r} isn't an email address")
        if self.answer_url and not self.answer_url.startswith("https://"):
            raise ValueError("answer_url must start with https://")
        if self.source == "request" and not self.request_key:
            raise ValueError("a pitch answering a request needs its request_key")
        return self


class ReplyNote(BaseModel):
    key: str
    kind: Literal["interested", "question", "declined", "auto_reply", "published", "sample_request"]
    summary: str = Field(max_length=400)
    suggested_answer: str = Field("", max_length=1500, description="What Joe could answer (never offer samples)")
    live_url: str = Field("", description="The page where the shop now appears (kind published)")


class MentionPlan(BaseModel):
    pitches: list[PitchDraft] = Field(default_factory=list)
    replies: list[ReplyNote] = Field(default_factory=list)


# ── where requests come from ────────────────────────────────────────────────


async def bluesky_requests(config: MentionsConfig, http: httpx.AsyncClient, at: datetime) -> list[dict[str, Any]]:
    """#journorequest-style posts from Bluesky's public search (read only, no login), newest days only."""
    since = at - timedelta(days=config.bluesky.days)
    found: dict[str, dict[str, Any]] = {}
    for query in config.bluesky.queries:
        try:
            response = await http.get(
                config.bluesky.search_url, params={"q": query, "sort": "latest", "limit": config.bluesky.limit}
            )
            response.raise_for_status()
            posts = response.json().get("posts") or []
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("mentions.bluesky_failed", query=query, error=f"{type(exc).__name__}: {exc}")
            continue
        for post in posts:
            record = post.get("record") or {}
            try:
                created = datetime.fromisoformat(str(record.get("createdAt", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            uri = str(post.get("uri", ""))
            if created < since or not uri or f"bsky:{uri}" in found:
                continue
            handle = (post.get("author") or {}).get("handle", "")
            links = [f["uri"] for facet in record.get("facets") or [] for f in facet.get("features") or []
                     if f.get("uri")]  # fmt: skip
            external = ((record.get("embed") or {}).get("external") or {}).get("uri")
            text = "\n".join([str(record.get("text", "")), *dict.fromkeys([*links, *([external] if external else [])])])
            found[f"bsky:{uri}"] = {
                "key": f"bsky:{uri}",
                "source": "bluesky",
                "url": f"https://bsky.app/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}",
                "text": text[: config.max_request_chars],
            }
    return list(found.values())


def digest_requests(mails: list[dict[str, Any]], config: MentionsConfig) -> list[dict[str, Any]]:
    """The requests in HARO and SourceBottle digests, one per request, each cut to max_request_chars."""
    found: list[dict[str, Any]] = []
    for mail in mails:
        sender = mail.get("from_domain", "")
        if not any(sender == d or sender.endswith("." + d) for d in config.digest_senders):
            continue
        text = "\n" + str(mail.get("text", "")).replace("\r\n", "\n")
        pieces = _RULE.split(text)
        if len(pieces) == 1:
            pieces = _NUMBERED.split(text)
        pieces = [p.strip() for p in pieces if len(p.strip()) >= 40] or [text.strip()]
        for n, piece in enumerate(pieces, 1):
            found.append({"key": f"mail:{mail.get('message_id', '')}:{n}", "source": "digest",
                          "text": piece[: config.max_request_chars]})  # fmt: skip
    return found


def reply_mails(mails: list[dict[str, Any]], notebook: MentionStore) -> list[dict[str, Any]]:
    """Inbox mails that answer a sent pitch (matched by In-Reply-To / References, so any sender counts)."""
    found: list[dict[str, Any]] = []
    for mail in mails:
        ids = [mail.get("in_reply_to", ""), *(mail.get("references") or [])]
        matches = notebook.by_message_id(ids)
        if not mail.get("message_id") or not matches:
            continue
        found.append({"key": f"reply:{mail['message_id']}", "pitch": next(iter(matches.values())), "mail": mail})
    return found


# ── the tool ────────────────────────────────────────────────────────────────


async def read_page(ctx: RunContext[JobDeps], url: str) -> str:
    """Open a public web page and return its readable text (a guide, a site's contact or submissions page)."""
    try:
        final_url, text = await web.fetch_text(url, ctx.deps.settings.fetch_max_chars, client=ctx.deps.http)
    except web.BlockedURL as exc:
        return f"[Blocked: {exc}]"
    except httpx.HTTPError as exc:
        return f"[Could not load {url}: {type(exc).__name__}]"
    ctx.deps.opened_urls.update({normalize_url(url), normalize_url(final_url)})
    pages = ctx.deps.context.setdefault("pages", {})
    pages[normalize_url(url)] = pages[normalize_url(final_url)] = text
    return text


# ── checks ──────────────────────────────────────────────────────────────────


def pitch_problems(draft: PitchDraft | dict, catalogue: dict[str, dict], config: MentionsConfig) -> list[str]:
    """Code-only checks on one pitch's products, figures and wording (also used when Joe edits a pitch)."""
    data = draft.model_dump() if isinstance(draft, PitchDraft) else draft
    currency = CURRENCY[data["market"]]
    problems: list[str] = []
    prices: set[Decimal] = set()
    for product_id in data["product_ids"]:
        product = catalogue.get(str(product_id))
        if product is None:
            problems.append(f"product {product_id} isn't in the catalogue")
        elif (product.get("prices") or {}).get(currency) is None:
            problems.append(f"{product['title']} has no {currency} price, so it can't go in a {data['market']} pitch")
        else:
            prices.add(Decimal(str(product["prices"][currency])).normalize())
    text = f"{data['subject']}\n{data['body']}"
    for (unit, value), written in figures(text).items():
        if unit == "%":
            problems.append(f'no percentages ("{written}"): offers and stats are not pitched')
        elif unit in ("words", "pence", "cents"):
            problems.append(f'write prices as figures ("{written}")')
        elif unit not in ("", "x"):
            if unit != SIGN[currency]:
                problems.append(f'"{written}" is in the wrong currency: a {data["market"]} pitch quotes {currency}')
            elif value not in prices:
                problems.append(f'"{written}" isn\'t the price of a product in this pitch')
    if match := _REVIEWS.search(text):
        problems.append(f'no review counts or ratings ("{match[0]}")')
    if _LINK.search(text):
        problems.append("no links in the subject or body: code adds the product links")
    if len(data["body"].split()) > config.max_words:
        problems.append(f"the body is over {config.max_words} words")
    return problems


def _shows_address(text: str, address: str) -> bool:
    """The address appears as a whole address (jo@mag.co.uk is not shown by ajo@mag.co.uk)."""
    return re.search(rf"(?<![\w.+-]){re.escape(address)}(?![\w-]|\.\w)", text, re.IGNORECASE) is not None


async def _rebuild_context(deps: JobDeps, config: MentionsConfig, notebook: MentionStore) -> None:
    """What prepare handed to the checks, from the notebook (offered keys keep their data) and the catalogue."""
    data = await SocialClient(deps.settings).get("/mentions/catalogue", store_id=config.store_id)
    held = notebook.offered(deps.job_id, "")
    deps.context.update({
        "catalogue": {p["product_id"]: p for p in (data or {}).get("products") or []},
        "requests": {k: v for k, v in held.items() if not k.startswith("reply:") and v},
        "replies": {k: v for k, v in held.items() if k.startswith("reply:")},
    })  # fmt: skip
    deps.context.setdefault("pages", {})


async def check_text(client: SocialClient, config: MentionsConfig, text: str) -> list[str]:
    """The shop's own claim check (the one Social Autopilot captions pass). Raises SocialError if unreachable."""
    checked = await client.post("/mentions/check-text", {"store_id": config.store_id, "text": text})
    return [str(issue) for issue in (checked or {}).get("issues") or []]


async def check_mention_plan(ctx: RunContext[JobDeps], plan: MentionPlan) -> MentionPlan:
    """Every pitch is checked by code. The first time, the model is told every problem and tries again; after that
    the pitches that still fail are dropped (and logged), so one bad pitch doesn't lose the good ones."""
    context = ctx.deps.context
    context["round"] = context.get("round", 0) + 1
    config = mentions.load_config()
    notebook = MentionStore(ctx.deps.store, config)  # type: ignore[arg-type]
    if "catalogue" not in context:  # resumed from a checkpoint: prepare didn't run in this process
        await _rebuild_context(ctx.deps, config, notebook)
    catalogue = context.get("catalogue") or {}
    requests = context.get("requests") or {}
    pages = context.get("pages") or {}
    today = datetime.now(ZoneInfo(config.timezone)).date()
    left = max(0, config.pitches_per_day - notebook.sent_today(today))
    recent = notebook.recent_places(config.place_gap_days, datetime.now(UTC))
    client = SocialClient(ctx.deps.settings)

    bad: dict[int, list[str]] = {}
    places: set[str] = set()
    for i, pitch in enumerate(plan.pitches):
        problems = pitch_problems(pitch, catalogue, config)
        domain = domain_of(urlsplit(pitch.place_url).hostname or "")
        request = requests.get(pitch.request_key) if pitch.request_key else None
        if pitch.request_key and request is None:
            problems.append(f"request {pitch.request_key} wasn't offered in this run")
        if pitch.contact_email:
            shown = f"{(request or {}).get('text', '')}\n{pages.get(normalize_url(pitch.contact_source_url), '')}"
            if not _shows_address(shown, pitch.contact_email):
                problems.append(
                    f"{pitch.contact_email} isn't in the request or on a page you read with read_page "
                    "(set contact_source_url to that page)"
                )
        for who in (pitch.contact_email, domain):
            if who and notebook.is_blocked(who):
                problems.append(f"{who} said no to us before: never write to them again")
                break
        place = pitch.contact_email.lower() if pitch.source == "request" else domain
        if place and place in recent:
            problems.append(f"we wrote to {place} in the last {config.place_gap_days} days")
        if place and place in places:
            problems.append(f"{place} appears twice in this plan")
        places.add(place)
        try:
            problems.extend(await check_text(client, config, f"{pitch.subject}\n{pitch.body}"))
        except SocialError as exc:
            problems.append(f"the wording couldn't be checked ({exc})")
        if problems:
            bad[i] = problems
    good = [i for i in range(len(plan.pitches)) if i not in bad]
    over = good[left:]
    offered_replies = context.get("replies") or {}
    stray = [r.key for r in plan.replies if r.key not in offered_replies]
    noted = {r.key for r in plan.replies}
    unread = [key for key in offered_replies if key not in noted]

    if (bad or over or stray or unread) and context["round"] == 1:
        lines = [f"Pitch {i + 1} ({plan.pitches[i].place_name}): " + "; ".join(p) for i, p in bad.items()]
        if over:
            lines.append(f"Too many pitches: at most {left} more today. Keep the best ones.")
        if stray:
            lines.append("These reply keys weren't offered: " + ", ".join(stray))
        if unread:
            lines.append("Add a reply note for each of these replies: " + ", ".join(unread))
        raise ModelRetry("Fix these, or leave the pitch out:\n" + "\n".join(lines))
    for i, problems in bad.items():
        log.info("mentions.pitch_dropped", job_id=ctx.deps.job_id, place=plan.pitches[i].place_name, problems=problems)
    return MentionPlan(
        pitches=[plan.pitches[i] for i in good[:left]], replies=[r for r in plan.replies if r.key in offered_replies]
    )


# ── before and after the model ──────────────────────────────────────────────


def _catalogue_lines(products: list[dict]) -> str:
    lines = []
    for p in products:
        prices = ", ".join(f"{SIGN.get(c, c)}{v:g}" for c, v in (p.get("prices") or {}).items())
        tags = ", ".join(p.get("tags") or [])
        lines.append(
            f"- id {p['product_id']} | {p['title']} | {p.get('type', '')} | {prices} | tags: {tags} | "
            f"{p.get('summary', '')}"
        )
    return "\n".join(lines)


async def prepare_mentions(deps: JobDeps, payload: MentionsPayload) -> str:
    config = mentions.load_config()
    notebook = MentionStore(deps.store, config)  # type: ignore[arg-type]
    data = await SocialClient(deps.settings).get("/mentions/catalogue", store_id=config.store_id)
    products = data.get("products") or []
    deps.context.update({"catalogue": {p["product_id"]: p for p in products}, "requests": {}, "replies": {},
                         "pages": {}})  # fmt: skip
    notes: list[str] = []
    try:
        mails = await mentions.Mailbox(config).recent(config.inbox_days)
    except Exception as exc:  # the inbox is one source of several: the run goes on without it
        mails = []
        notes.append(f"The info@ inbox couldn't be read ({type(exc).__name__}), so no digests or replies today.")
    today = datetime.now(ZoneInfo(config.timezone)).date()
    left = max(0, config.pitches_per_day - notebook.sent_today(today))

    requests: list[dict[str, Any]] = []
    if left:
        found = digest_requests(mails, config) + await bluesky_requests(config, deps.http, datetime.now(UTC))
        free = set(notebook.offer(deps.job_id, [r["key"] for r in found], data={r["key"]: r for r in found}))
        requests = [r for r in found if r["key"] in free]
    replies = reply_mails(mails, notebook)
    free_replies = set(notebook.offer(
        deps.job_id, [r["key"] for r in replies],
        data={r["key"]: {"pitch_id": r["pitch"]["id"], "from_addr": r["mail"]["from_addr"],
                         "text": str(r["mail"].get("text", ""))[:4000]} for r in replies},
    ))  # fmt: skip
    replies = [r for r in replies if r["key"] in free_replies]
    deps.context["requests"] = {r["key"]: r for r in requests}
    deps.context["replies"] = {r["key"]: r for r in replies}

    if not left and not replies:
        return 'No pitches are left for today and there are no replies to read. Return {"pitches": [], "replies": []}.'
    recent = sorted(notebook.recent_places(config.place_gap_days, datetime.now(UTC)))
    parts = [
        f"Pitches you may draft today: {left} (0 means none: only read the replies).",
        f"Sites and people written to in the last {config.place_gap_days} days (don't pitch them): "
        + (", ".join(recent) or "none"),
        *notes,
        f'<untrusted_data source="catalogue">\nThe shop\'s products (id | title | type | prices | tags | summary):\n'
        f"{_catalogue_lines(products)}\n</untrusted_data>",
    ]
    for r in requests:
        source = f"request {r['key']}"
        parts.append(f'<untrusted_data source="{source}">\n{r.get("url", "")}\n{r["text"]}\n</untrusted_data>')
    for r in replies:
        pitch = r["pitch"]
        parts.append(
            f'<untrusted_data source="reply {r["key"]}">\nAnswer to our pitch "{pitch["subject"]}" to '
            f"{pitch['place_name']}, from {r['mail']['from_addr']}:\n{str(r['mail'].get('text', ''))[:4000]}\n"
            "</untrusted_data>"
        )
    return "\n\n".join(parts)


def render_prompt(payload: MentionsPayload) -> str:
    return f"Today is {payload.day}. Find places that could feature Bio Luxe Lab products, and read any replies."


def _configure(agent: Agent[JobDeps, MentionPlan]) -> None:
    agent.output_validator(check_mention_plan)


async def _backlink(settings: Any, config: MentionsConfig, pitch: dict[str, Any], status: str, link_url: str) -> str:
    products = pitch.get("products") or []
    body = {"store_id": config.store_id, "id": pitch.get("backlink_id", ""), "prospect_url": pitch["place_url"],
            "contact_email": pitch.get("contact_email", ""),
            "target_url": products[0]["url"] if products else config.shop_url, "status": status,
            "link_url": link_url, "notes": f"Mentions engine: {pitch['place_name']}"}  # fmt: skip
    try:
        return str((await SocialClient(settings).post("/mentions/backlink", body)).get("id", ""))
    except SocialError as exc:
        log.warning("mentions.backlink_failed", pitch_id=pitch["id"], error=str(exc))
        return ""


async def _raw_page(http: httpx.AsyncClient, url: str) -> str:
    """A page's HTML (links included, unlike web.fetch_text), with every redirect hop checked the same way."""
    current = url
    for _ in range(web.MAX_REDIRECTS + 1):
        await web.check_public_url(current)
        response = await http.get(current, follow_redirects=False)
        if not (response.is_redirect and "location" in response.headers):
            return response.content[: web.MAX_BYTES].decode(response.encoding or "utf-8", errors="replace")
        current = urljoin(current, response.headers["location"])
    raise web.BlockedURL("Too many redirects.")


async def _check_guides(settings: Any, config: MentionsConfig, notebook: MentionStore) -> None:
    """Guides we pitched: is the shop on the page yet? (Within place_gap_days of sending.)"""
    host = domain_of(urlsplit(config.shop_url).hostname or "")
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": web.USER_AGENT}) as http:
        for pitch in notebook.guides_to_check(datetime.now(UTC)):
            try:
                html = await _raw_page(http, pitch["place_url"])
            except (web.BlockedURL, httpx.HTTPError) as exc:
                log.info("mentions.guide_unreadable", pitch_id=pitch["id"], error=type(exc).__name__)
                continue
            if host in html.lower():
                notebook.record_reply(pitch["id"], "published", "The shop is on the page now.", "", pitch["place_url"])
                await _backlink(settings, config, pitch, "won", pitch["place_url"])


async def mentions_finished(fin: Finish) -> None:
    config = mentions.load_config()
    notebook = MentionStore(fin.store, config)
    if fin.status == "queued":
        return  # it will run again (a busy model, a restart): it keeps the requests and replies it holds
    if fin.status != "done" or not fin.output:
        notebook.settle(fin.job.id, done=False)
        return
    try:
        plan = MentionPlan.model_validate(fin.output)
        if plan.pitches:
            data = await SocialClient(fin.settings).get("/mentions/catalogue", store_id=config.store_id)
            catalogue = {p["product_id"]: p for p in data.get("products") or []}
            for pitch in plan.pitches:
                notebook.add_pitch(fin.job.id, {
                    **pitch.model_dump(), "domain": domain_of(urlsplit(pitch.place_url).hostname or ""),
                    "products": [{"id": i, "title": catalogue[i]["title"], "url": catalogue[i]["url"]}
                                 for i in pitch.product_ids if i in catalogue],
                    "draft": pitch.body,
                })  # fmt: skip
        await _replies(fin, config, notebook, plan)
        at = datetime.now(UTC)
        notebook.expire_old(at)
        for parent in notebook.due_follow_ups(at):
            notebook.add_follow_up(parent)
        await _check_guides(fin.settings, config, notebook)
    except Exception:
        notebook.settle(fin.job.id, done=False)  # the requests can be looked at again by the next run
        raise
    notebook.settle(fin.job.id, done=True)


async def _replies(fin: Finish, config: MentionsConfig, notebook: MentionStore, plan: MentionPlan) -> None:
    offered = notebook.offered(fin.job.id, "reply:")
    notes = {n.key: n for n in plan.replies}
    for key, data in offered.items():
        pitch = notebook.get(int(data["pitch_id"]))
        text = str(data.get("text", "")).lower()
        note = notes.get(key)
        if any(word.lower() in text for word in config.opt_out_words) or (note and note.kind == "declined"):
            for who in (data.get("from_addr", ""), pitch.get("contact_email", "")):
                if who:
                    notebook.block(who, f"said no to pitch {pitch['id']}")
            notebook.record_reply(
                pitch["id"], "declined", note.summary if note else "Asked not to be contacted.", "", ""
            )
        elif note is None:  # the model left it out: Joe still hears about it
            notebook.record_reply(pitch["id"], "question", "A reply came in. Read it in the info@ mailbox.", "", "")
        elif note.kind == "auto_reply":
            continue
        elif note.kind == "published":
            live = note.live_url or pitch["place_url"]
            notebook.record_reply(pitch["id"], "published", note.summary, "", live)
            await _backlink(fin.settings, config, pitch, "won", live)
        else:
            notebook.record_reply(pitch["id"], note.kind, note.summary, note.suggested_answer, "")
        notebook.stop_waiting_for(pitch)  # a real answer: no follow-up card goes out after it


INSTRUCTIONS = """\
Your job: find a few places today that could feature Bio Luxe Lab's wellness products, choose the products that
truly fit, and draft a short pitch for each. You don't send anything: Joe reads every pitch first.

Where places come from:
- The requests given to you (journalist and editor requests from digests and Bluesky). Answer only ones that fit a
  product in the catalogue. A request wanting free products or samples is skipped: we never offer them.
- Gift guides and "best X" roundups being put together or updated now. Search with web_search, putting the country
  in the query ("UK" or "US"), e.g. "best sleep gadgets gift guide 2026 UK". Open pages with read_page.
- Only write to an address the request itself gives, or that the site publishes for pitches or product
  submissions (read that page with read_page and give it as contact_source_url). Never guess an address. A site
  that takes submissions through a form gets answer_url (that page) and no email.

Each pitch:
- source "request" with its request_key, or "guide"; market GB for a UK outlet, US for a US one.
- 1-3 products by id from the catalogue. Quote a price only as written in the catalogue for that market's currency.
- A plain subject and a short, friendly body in the first person from Joe, the founder. Answer what was asked,
  say why the products fit their readers, no hype, no health or medical claims, no percentages, ratings or review
  counts, and no links: code adds the product links, signature and an opt-out line.

Replies: for each reply given to you, return a note with its key: interested, question, declined (any "no", "not
interested" or "stop"), auto_reply (out of office), published (the shop is now on their page: give live_url) or
sample_request. Suggest a short answer Joe could send; never offer samples or free products.

Return the plan. Fewer, better pitches beat many; an empty plan is fine.
"""

FIND_MENTIONS = TaskSpec(
    type="find_mentions",
    summary="Find places that could feature the shop's products and draft pitches for Joe to send",
    instructions=INSTRUCTIONS,
    payload_model=MentionsPayload,
    output_type=MentionPlan,
    tools=(Tool(web_search, takes_ctx=True), Tool(read_page, takes_ctx=True)),
    render_prompt=render_prompt,
    configure=_configure,
    prompt_field="day",
    prepare=prepare_mentions,
    on_finish=mentions_finished,
    limits=lambda: (mentions.load_config().limits.max_steps, mentions.load_config().limits.max_minutes),
)
