"""Promote an event: `promote_event` reads the event pages and plans where to promote it; then one
`promote_post` job per place (listing site, Facebook group, forum, or the event type's own Facebook/LinkedIn Page)
posts it there, fully by itself, in the agent's browser. It never waits for Joe: a place only a person could
finish gets an email from the event type's address if it can be a listing, or is left out with the reason.

Each task has an event type (task_agent.event_types): Comedy, Bloomsbury speakers, … The type gives the agent its
email, its own Eventbrite/Meetup logins and its Pages. Social Autopilot is only for Bio Luxe Lab, so promotions
never post through it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator
from pydantic_ai import ModelRetry, RunContext, Tool

from task_agent.guardrails import wrap_untrusted
from task_agent.promotion import (
    DONE_OK,
    MAX_ASKS,
    PACED_KINDS,
    WAIT_FOR_JOE,
    PromotionStore,
    download_image,
    host_of,
    need_owner,
    normalize,
    pace,
    parse_local,
)
from task_agent.tasks.base import Finish, JobDeps, TaskSpec
from task_agent.tasks.research import fetch_page as research_fetch_page
from task_agent.tools import browser as b
from task_agent.tools import web

_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"https?://[^\s<>\"']+")
YES = {"yes", "y", "true", "1", "mine", "ours", "our event", "my event"}
NO = {"no", "n", "false", "0", "not mine", "theirs", "someone else's"}


def parse_urls(value: Any) -> list[str]:
    if isinstance(value, list):
        value = "\n".join(str(v) for v in value)
    urls = []
    for url in _URL.findall(str(value or "")):
        url = url.rstrip(".,;)]}")
        if url not in urls:
            urls.append(url)
    return urls


# ── shapes ──────────────────────────────────────────────────────────────────


class PromotePayload(BaseModel):
    brief: str = Field(min_length=5, max_length=6_000)  # the filled-in template text
    event_type: str = Field("", max_length=60)  # key of an event type (task_agent.event_types)
    event_urls: list[str] = Field(min_length=1, max_length=6)
    post_from: str = Field("", max_length=2_000)
    tag: str = Field("", max_length=1_000)
    signup_email: str = Field("", max_length=200)
    my_event: bool = True
    notes: str = Field("", max_length=2_000)
    reuse_from: int | None = None
    max_places: int = Field(15, ge=1, le=30)

    @field_validator("event_urls", mode="before")
    @classmethod
    def _urls(cls, value: Any) -> list[str]:
        urls = parse_urls(value)
        if not urls:
            raise ValueError("add at least one event link (starting with https://)")
        return urls

    @field_validator("my_event", mode="before")
    @classmethod
    def _yes_no(cls, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        text = str(value or "").strip().lower().rstrip(".!")
        if not text or text in YES:
            return True
        if text in NO:
            return False
        raise ValueError("answer yes or no")

    @field_validator("signup_email")
    @classmethod
    def _email(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("that doesn't look like an email address")
        return value

    @field_validator("reuse_from", mode="before")
    @classmethod
    def _reuse(cls, value: Any) -> int | None:
        return int(value) if str(value or "").strip().isdigit() else None


class EventDetails(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    starts_at: str = Field("", description="Start in UK time, e.g. 2026-11-15T19:00. Blank only if it's ongoing")
    ongoing: bool = Field(False, description="True only for something without a date, e.g. lessons people book anytime")
    ends_at: str = Field("", description="End in UK time, if known")
    venue: str = ""
    address: str = ""
    town: str = Field("", description="Town or city, for finding local places")
    online: bool = False
    online_url: str = ""
    price: str = Field("", description="e.g. Free, £10, £5–£15")
    ticket_url: str = Field("", description="The best link for people to book or find out more")
    organiser: str = ""
    description: str = Field("", max_length=3_000, description="What it is, from the event pages, in plain words")
    category: str = Field("", description="e.g. Health & wellness workshop")
    image_url: str = ""


class Place(BaseModel):
    kind: Literal["listing", "group", "forum", "outreach"]
    name: str = Field(min_length=2, max_length=200)
    url: str = Field(description="The exact web address of the site, group or forum (one you saw)")
    why: str = Field("", max_length=400, description="Why it suits this event")
    account: str = Field(
        "", max_length=200, description="Which of Joe's accounts to use there, e.g. Facebook: joe.bains"
    )


class PromotionPlan(BaseModel):
    event: EventDetails
    places: list[Place] = Field(default_factory=list, max_length=30)
    notes: str = Field("", max_length=4_000, description="Anything Joe should know (missing details, doubts)")


class PlacePayload(BaseModel):
    target_id: int
    promotion_id: int
    kind: Literal["listing", "group", "forum", "outreach", "page"]
    name: str
    url: str
    why: str = ""
    account: str = ""
    event: EventDetails
    event_urls: list[str] = Field(default_factory=list)
    event_type: str = ""
    post_from: str = ""
    tag: str = ""
    signup_email: str = ""
    my_event: bool = True
    notes: str = ""
    image_path: str = ""
    resumed_after_joe: bool = False
    emailed_to: str = ""  # the site's address this job emailed (at most one email per place, retries included)
    email_ids: list[str] = Field(default_factory=list)  # Message-IDs we sent there, to recognise the answers
    email_body: str = ""


class PlaceResult(BaseModel):
    status: Literal["posted", "already_listed", "skipped", "failed"]
    url: str = Field("", description="Address of the live listing or post (open it to check before finishing)")
    note: str = Field("", max_length=600, description="One or two sentences: what you did, or why not")
    login_used: str = Field("", description="Site key of a saved login you used, if any")


# ── shared tools ────────────────────────────────────────────────────────────


async def web_search(ctx: RunContext[JobDeps], query: str) -> str:
    """Search the web. Returns titles, links and snippets. Open the promising ones before relying on them."""
    result = await web.search(query)
    ctx.deps.seen_domains.update(b._domains(result))
    return result


async def fetch_page(ctx: RunContext[JobDeps], url: str) -> str:
    """Read a public web page as plain text (quicker than the browser; no logins, no buttons)."""
    text = await research_fetch_page(ctx, url)
    if not text.startswith("[Blocked") and not text.startswith("[Could not"):
        ctx.deps.seen_domains.add(host_of(url))
    return text


def _seen(deps: JobDeps) -> set[str]:
    seen = set(deps.seen_domains)
    seen.update(host_of(u) for u in deps.opened_urls)
    if deps.browser:
        seen.update(host_of(u) for u in deps.browser.visited(deps.owner))
    return {s for s in seen if s}


def _known(host: str, seen: set[str]) -> bool:
    return any(host == s or host.endswith("." + s) or s.endswith("." + host) for s in seen)


# ── promote_event: plan ─────────────────────────────────────────────────────

PLAN_INSTRUCTIONS = """\
Your job: plan where to promote one event so local people who'd enjoy it find it. You don't post anything:
other workers post to each place you choose, one at a time. Use the browser and the web to look; don't sign up,
join, post or change anything while planning.

1. Work out the event's details from the event pages given to you: title, start and end (UK time, like
   2026-11-15T19:00), venue, address, town, online or not, price, the best link for people to book, organiser,
   a plain description and the picture's address. Use only what the pages say; leave unknown details blank.
   Something without a date (lessons, a class people book anytime) is ongoing: true, with start and end blank.
2. Find good places to promote it (up to the number asked):
   - kind "listing": free event listing websites and "what's on" pages where an organiser can add an event
     (for example Eventbrite, Meetup, AllEvents, local council, newspaper, radio or venue what's-on pages). Only
     if it's our own event. Leave out the sites in the event links (it's already there).
   - kind "group": Facebook groups for the town or the topic. Start with the groups Joe is in: open
     https://www.facebook.com/groups/joins/ in the browser. Prefer groups whose rules allow events or promotions.
   - kind "forum": community sites where event posts are allowed: Reddit communities for the town or topic,
     Nextdoor, local forums and noticeboards.
   - kind "outreach": an organisation we email personally, because its people would come or it can tell many who would.
     This is where you earn your keep, so be inventive. First think hard about who would love this event and why they'd
     come on that date, then who already has those people's attention: for example offices near the venue with a
     social club, student societies, language schools, hostels and hotels that suggest things to do, newsletters,
     podcasts, local bloggers and press, clubs whose members want a night out, nearby businesses that could swap a
     mention. Don't stop at these examples: find angles nobody else would think of. In "why", write the angle: who
     they reach and the one reason they'd say yes. Give the page that shows their public contact email. Only
     organisations with an address published for enquiries, never a private person's own address. Only if it's our
     own event. Aim for about half of the places, all different kinds of organisation.
   Check each one is real, active and suits this event, and give its exact address. Never invent a place or an
   address: only use ones you saw in a search result or a page.
3. For each place say which of Joe's accounts to use there, if it matters (the event type's own logins, or his
   shared Facebook login). Don't list the event type's own Facebook Page or LinkedIn Page: they're added for you.
Return the plan when you're done.
"""

EXTRACT_JS = """() => {
  const out = {ld: [], meta: {}, title: document.title || ''};
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    out.ld.push((s.textContent || '').slice(0, 20000));
  }
  for (const m of document.querySelectorAll('meta[property], meta[name]')) {
    const key = m.getAttribute('property') || m.getAttribute('name') || '';
    if (/^(og:|twitter:|event:|description$)/.test(key)) {
      out.meta[key] = (m.getAttribute('content') || '').slice(0, 1000);
    }
  }
  out.text = (document.body ? document.body.innerText : '').slice(0, 7000);
  return out;
}"""


def events_in_ld(blocks: list[str]) -> list[dict[str, Any]]:
    """schema.org Event objects in a page's JSON-LD (Eventbrite and Meetup publish these)."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if any(isinstance(k, str) and k.endswith("Event") for k in kinds):
                found.append(node)
            for key in ("@graph", "mainEntity", "subEvent"):
                if key in node:
                    walk(node[key])

    for block in blocks:
        try:
            walk(json.loads(block))
        except (ValueError, TypeError):
            continue
    return found[:3]


def page_image(events: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    """The event's picture as its own page gives it: the structured event data's image, else the share picture."""

    def first(value: Any) -> str:
        if isinstance(value, list):
            return next((found for found in map(first, value) if found), "")
        if isinstance(value, dict):
            return first(value.get("url") or value.get("contentUrl"))
        text = value.strip() if isinstance(value, str) else ""
        return text if text.startswith(("http://", "https://")) else ""

    for event in events:
        if found := first(event.get("image")):
            return found
    return first(meta.get("og:image")) or first(meta.get("twitter:image"))


async def read_event_page(deps: JobDeps, url: str) -> str:
    """One event page, as data for the model: structured event data first, then meta tags and the start of the text."""
    data: dict[str, Any] | None = None
    if deps.browser is not None:
        try:
            await web.check_public_url(url)
            page = await deps.browser.page(deps.owner)
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(2_500)
            data = await page.evaluate(EXTRACT_JS)
        except Exception as exc:
            data = None
            note = f"[The browser couldn't open it: {type(exc).__name__}]"
        else:
            note = ""
    if data is None:
        try:
            _, text = await web.fetch_text(url, 8_000, client=deps.http)
            deps.opened_urls.add(url)
            return text
        except Exception as exc:
            return wrap_untrusted(url, f"{note} [Couldn't read this page: {type(exc).__name__}]")
    deps.seen_domains.add(host_of(url))
    parts = [f"Page title: {data.get('title', '')}"]
    events = events_in_ld(data.get("ld") or [])
    picture = page_image(events, data.get("meta") or {})
    if picture and picture not in deps.event_images:
        deps.event_images.append(picture)  # kept by code: the model often leaves the picture out of its plan
    if events:
        parts.append("Structured event data on the page:\n" + json.dumps(events, ensure_ascii=False)[:6_000])
    if data.get("meta"):
        parts.append("Page tags:\n" + "\n".join(f"{k}: {v}" for k, v in data["meta"].items()))
    parts.append("Page text (start):\n" + str(data.get("text") or ""))
    return wrap_untrusted(url, "\n\n".join(parts))


async def prepare_plan(deps: JobDeps, payload: PromotePayload) -> str:
    sections = []
    for url in payload.event_urls[:4]:
        sections.append(f"Event page {url}:\n{await read_event_page(deps, url)}")
    if deps.store is not None and payload.reuse_from:
        reused = PromotionStore(deps.store).reusable(payload.reuse_from)
        if reused:
            listed = "\n".join(f"- {t['kind']}: {t['name']} {t['url']}" for t in reused)
            sections.append(
                "These places worked for the last event and will be used again automatically, so don't list them:\n"
                + listed
            )
    kind_text = type_section(deps, payload.event_type)
    if kind_text:
        sections.insert(0, kind_text)
    return "\n\n".join(sections)


def type_section(deps: JobDeps, key: str) -> str:
    """What the agent is told about the task's event type: email, Pages, logins (no passwords)."""
    if not key or deps.store is None:
        return ""
    from task_agent.event_types import EventTypeStore, describe_for_agent

    try:
        kind = EventTypeStore(deps.store).get(key)
    except LookupError:
        return f"(The event type '{key}' no longer exists; use the shared logins only.)"
    logins = deps.accounts.list(event_type=key) if deps.accounts is not None else []
    return describe_for_agent(kind, logins)


async def prepare_place(deps: JobDeps, payload: PlacePayload) -> str:
    return type_section(deps, payload.event_type)


def render_plan_prompt(payload: PromotePayload) -> str:
    accounts = payload.post_from.strip() or "(the event type's logins below, and Joe's shared Facebook login)"
    return (
        f"Joe's request:\n{payload.brief}\n\n"
        f"Event links:\n" + "\n".join(f"- {u}" for u in payload.event_urls) + "\n"
        f"Joe's accounts to post from:\n{accounts}\n"
        f"Handles to tag: {payload.tag.strip() or '(see the event type, if any)'}\n"
        f"Our own event: {'yes' if payload.my_event else 'no, someone else runs it: only share it, no listings'}\n"
        f"Find up to {payload.max_places} places.\n"
        + (f"Notes from Joe: {payload.notes}\n" if payload.notes.strip() else "")
    )


def check_plan(ctx: RunContext[JobDeps], plan: PromotionPlan) -> PromotionPlan:
    tz = ZoneInfo(ctx.deps.settings.store_timezone)
    undated = plan.event.ongoing and not plan.event.starts_at.strip()
    if not undated and parse_local(plan.event.starts_at, tz) is None:
        raise ModelRetry(
            f"starts_at '{plan.event.starts_at}' isn't a date and time like 2026-11-15T19:00. "
            "If this has no date at all, such as lessons, leave it blank and set ongoing to true."
        )
    seen = _seen(ctx.deps)
    unseen = [p.url for p in plan.places if not _known(host_of(p.url), seen)]
    if unseen:
        raise ModelRetry(
            "These places' addresses never came up in your searches or pages: "
            + ", ".join(unseen)
            + ". Find them with web_search or open them, or leave them out. Never guess an address."
        )
    if not plan.event.image_url.strip() and ctx.deps.event_images:
        plan.event.image_url = ctx.deps.event_images[0]
    return plan


def _configure_plan(agent: Any) -> None:
    agent.output_validator(check_plan)


async def plan_finished(fin: Finish) -> None:
    """Turn the plan into places: reused + new, own channels now, listing sites next, groups/forums paced."""
    if fin.status != "done" or fin.output is None:
        return
    store, settings, job = fin.store, fin.settings, fin.job
    ps = PromotionStore(store)
    if ps.for_promotion(job.id):
        return  # already planned (a resumed job)
    plan = PromotionPlan.model_validate(fin.output)
    payload = PromotePayload.model_validate(job.payload)
    tz = ZoneInfo(settings.store_timezone)
    start = now_utc()
    event_start = parse_local(plan.event.starts_at, tz)
    if not (job.template_values or {}).get("_title"):
        store.rename(job.id, f"Promote: {plan.event.title}")
    image_path = await download_image(
        plan.event.image_url, settings.path(settings.db_path).parent / "promotions" / str(job.id)
    )

    places: list[tuple[Place, str]] = []
    seen_urls: set[str] = {normalize(u) for u in payload.event_urls}
    if payload.reuse_from:
        for old in ps.reusable(payload.reuse_from):
            place = Place(kind=old["kind"], name=old["name"], url=old["url"], why=old["why"] or "Worked last time",
                          account=old["account"])  # fmt: skip
            if normalize(place.url) not in seen_urls:
                places.append((place, "reused"))
                seen_urls.add(normalize(place.url))
    for place in plan.places:
        if normalize(place.url) not in seen_urls:
            places.append((place, "found"))
            seen_urls.add(normalize(place.url))

    from task_agent.tasks import TASKS

    spec = TASKS["promote_post"]
    too_late = event_start is not None and event_start <= start
    paced = [(p, s) for p, s in places if p.kind in PACED_KINDS]
    slots = iter(pace(len(paced), start=start, last_paced=ps.last_paced(), event_start=event_start, tz=tz))
    order = 0
    for place, source in places:
        target_id = ps.add(job.id, kind=place.kind, name=place.name, url=place.url, why=place.why,
                           account=place.account, source=source)  # fmt: skip
        if too_late:
            ps.update(target_id, status="skipped", note="The event has already started.")
            continue
        if place.kind in ("listing", "outreach") and not payload.my_event:
            ps.update(target_id, status="skipped", note="Not our event, so it's shared but not listed as ours.")
            continue
        if place.kind in PACED_KINDS:
            when = next(slots)
            if when is None:
                ps.update(target_id, status="skipped", note="Too close to the event to post at a polite pace.")
                continue
        else:
            order += 1
            when = start + timedelta(seconds=order)
        child = PlacePayload(
            target_id=target_id, promotion_id=job.id, kind=place.kind, name=place.name, url=place.url,
            why=place.why, account=place.account, event=plan.event, event_urls=payload.event_urls,
            event_type=payload.event_type, post_from=payload.post_from, tag=payload.tag,
            signup_email=payload.signup_email,
            my_event=payload.my_event, notes=payload.notes, image_path=image_path,
        )  # fmt: skip
        child_id, _ = store.enqueue(
            spec.type,
            f"{plan.event.title[:60]} → {place.name[:50]}",
            child.model_dump(mode="json"),
            spec.tool_names,
            priority=1 if place.kind == "listing" else 0,
            run_at=when,
            created_by="promotion",
            parent_id=job.id,
        )
        ps.update(target_id, status="queued", job_id=child_id, scheduled_at=iso_utc(when))

    # The event type's own Facebook Page and LinkedIn Page (posted in the browser, like any other place).
    # Social Autopilot is only for Bio Luxe Lab, so it's never used here.
    if not too_late and payload.event_type:
        from task_agent.event_types import EventTypeStore

        try:
            kind = EventTypeStore(store).get(payload.event_type)
        except LookupError:
            kind = None
        pages = []
        if kind and kind["facebook_page"]:
            pages.append((f"Facebook Page: {kind['facebook_page']}", _page_url(kind["facebook_page"], "facebook")))
        if kind and kind["linkedin_page"]:
            pages.append((f"LinkedIn Page: {kind['linkedin_page']}", _page_url(kind["linkedin_page"], "linkedin")))
        for name, url in pages:
            if normalize(url) in seen_urls:
                continue
            order += 1
            when = start + timedelta(seconds=order)
            target_id = ps.add(job.id, kind="page", name=name[:200], url=url, why="This event type's own Page",
                               account="Joe's shared login, posting as the Page", source="own")  # fmt: skip
            child = PlacePayload(
                target_id=target_id, promotion_id=job.id, kind="page", name=name, url=url,
                why="This event type's own Page", account="Joe's shared login, posting as the Page",
                event=plan.event, event_urls=payload.event_urls, event_type=payload.event_type,
                my_event=payload.my_event, notes=payload.notes, image_path=image_path,
            )  # fmt: skip
            child_id, _ = store.enqueue(
                spec.type, f"{plan.event.title[:60]} → {name[:50]}", child.model_dump(mode="json"), spec.tool_names,
                priority=1, run_at=when, created_by="promotion", parent_id=job.id,
            )  # fmt: skip
            ps.update(target_id, status="queued", job_id=child_id, scheduled_at=iso_utc(when))


def _page_url(value: str, site: str) -> str:
    """A Page's address: as given if it's a link, else a search for it on that site."""
    value = value.strip()
    if value.startswith("http"):
        return value
    from urllib.parse import quote_plus

    if site == "facebook":
        return f"https://www.facebook.com/search/pages/?q={quote_plus(value)}"
    return f"https://www.linkedin.com/search/results/companies/?keywords={quote_plus(value)}"


def now_utc() -> datetime:
    from task_agent.db import now

    return now()


def iso_utc(value: datetime) -> str:
    from task_agent.db import iso

    return iso(value)


async def email_site(ctx: RunContext[JobDeps], to: str, subject: str, body: str) -> str:
    """Email this place from this event type's own address: a listing site whose form can't be finished, or an
    outreach organisation. The address must be shown on the page that's open now. One email per place. Plain
    text body."""
    from task_agent.event_types import EMAIL, EventTypeError, EventTypeStore

    p, store, to = ctx.deps.payload, ctx.deps.store, to.strip().lower()
    if store is None or p.kind not in ("listing", "outreach") or not p.event_type or not p.my_event:
        return "[Only listing sites and outreach places can be emailed, about our own events.]"
    if p.emailed_to:
        return f"[Already emailed {p.emailed_to} about this. Finish now.]"
    if not EMAIL.fullmatch(to):
        return "[That isn't an email address.]"
    if p.kind == "outreach":
        with store._connect() as db:
            # Once ever per address, whichever show it was: nobody gets a pitch every fortnight.
            if db.execute("SELECT 1 FROM agent_jobs WHERE type = 'promote_post' AND payload ->> '$.emailed_to' = ?",
                          (to,)).fetchone():  # fmt: skip
                return f"[{to} has had an email from us before. Don't write again: finish with status skipped.]"
        body = f"{body.strip()[:3_800]}\n\nIf you'd rather not hear from us, just reply and say so."
    page = await b._page(ctx.deps)
    shown = {a.lower().rstrip(".") for a in _EMAIL_IN_TEXT.findall(await page.aria_snapshot(mode="ai", timeout=15_000))}
    if to not in shown:
        return f"[{to} isn't on the open page. Open the page that shows it first; never guess an address.]"
    # Saved before sending, so a restart can never send it twice.
    p.emailed_to = to
    store.update_payload(ctx.deps.job_id, {"emailed_to": to})
    try:
        text = body.strip()[:4_000]
        sent = await EventTypeStore(store).send_email(p.event_type, to, " ".join(subject.split())[:150], text)
    except (EventTypeError, LookupError, OSError) as exc:  # smtplib's errors are OSErrors
        p.emailed_to = ""
        store.update_payload(ctx.deps.job_id, {"emailed_to": ""})
        return f"[The email wasn't sent ({type(exc).__name__}). Finish with status failed and say so.]"
    store.update_payload(ctx.deps.job_id, {"email_ids": [sent], "email_body": text})
    return f"Sent to {to}. Finish with status skipped now."


# ── promote_post: one place ─────────────────────────────────────────────────

POST_INSTRUCTIONS = """\
Your job: promote one event in one place on the web, by yourself, in your own browser (it keeps its logins).
Work carefully, like a person who wants it done right first time. Only use tabs you opened.

1. Open the place. Logins: saved_logins lists the ones for this task (this event type's own, plus shared ones such
   as Facebook) and type_saved_login fills a username or password (you never see passwords).
   Eventbrite and Meetup: Joe has a separate account for each event type, and the browser may be logged in to another
   type's account. Before creating anything, open the account or profile menu and check whose account it is. If
   it isn't this event type's account (its email is given below), log out and log in with this type's saved login.
   If there's no account and organisers can join free, sign up with this event type's email: call save_new_login
   first, then use type_saved_login for the password box.
2. Codes and verification emails: use check_inbox (this type's inbox) to get the code or link the site just sent;
   open a link with open_page. Never guess codes, and never try to get past a captcha.
   Nobody is waiting to help. If only a person can do the next step (a captcha, a code sent by text, a 2-step
   login, a payment, a detail you don't have, or the inbox still has nothing after 6 checks):
   - kind "listing": look for the site's contact email (its contact, about or submit page). If it shows one, open
     that page and call email_site with a short, friendly request to list the event and all its details, then
     finish with status skipped and say what stopped you.
   - otherwise, or if there's no address: call ask_joe with the reason. That ends this place and Joe reads it later.
3. Check it isn't already there (search the site or group for the event's title). If it is, finish with status
   already_listed and its address.
4. kind "listing": create the event as its organiser with exactly the event's details: title, start and end
   (UK time), venue and address (or online), price, booking link, description, category and the event picture
   (upload_event_image). Free listings only.
   kind "page": this is the event type's own Facebook or LinkedIn Page. Post as the Page, not as Joe: on Facebook
   switch to the Page (profile menu → the Page's name) or use the Page's own "Create post"; on LinkedIn use the
   Page's admin view ("Create a post" as the Page). Write a short post with what, when, where, price and the
   booking link, with the event picture if you can. Check the Page hasn't already posted this event.
   kind "group" or "forum": read the rules first (About, rules or sidebar). If they don't allow event or
   promotional posts, finish with status skipped and say why. If Joe isn't a member, ask to join this one group;
   if that needs approval, finish skipped with note "asked to join". Otherwise write a short, friendly post in
   your own words for this audience: what it is, when, where, price and the link, tagging the handles given if
   the site supports it. Write it fresh for this place; don't paste the same text everywhere.
   kind "outreach": read their site first, so you know who they are and what they care about. Open the page that shows
   their contact email and call email_site once. Write like a friendly person, not a mailshot: under 150 words, a
   subject line made for them, why it suits their people in particular, date, time, venue, price, booking link,
   and one easy thing to ask of them. Say you're writing for the event's organiser. Only use facts from the event
   details: no made-up reviews or numbers, and no discounts, free tickets or money offers unless Joe's notes give
   them. Then finish with status skipped (it's recorded as emailed). No form, sign-up or post is needed.
5. Press the final Post / Publish / Submit button yourself. Then open the new listing or post to check it's live
   (or waiting for the site's approval) and finish with status posted and its address.

Only enter details you were given: the event's own details, this event type's email, Joe's name. Never make
anything up (no invented phone numbers, addresses, names or links). Leave optional boxes you have nothing for
empty; if a required box needs something you don't have (a phone number, say), treat it as in step 2.
Never pay, change account or privacy settings, delete anything, message people privately
(email_site to a listing site or outreach place is fine), or post twice in the
same place. If the site is broken or refuses, finish with status failed and say why in the note.
"""


def render_post_prompt(p: PlacePayload) -> str:
    event = p.event
    lines = [
        f"Place: {p.name} ({p.kind}) {p.url}",
        f"Why it was chosen: {p.why}" if p.why else "",
        f"Account to use there: {p.account}" if p.account else "",
        f"Joe's accounts: {' '.join(p.post_from.split()) or '(the shared browser logins)'}",
        f"Handles to tag: {' '.join(p.tag.split()) or '(none)'}",
        f"Email for new sign-ups: {p.signup_email or _signup_fallback(p)}",
        "It's ongoing, with no date: say so, never make one up. If a form insists on a date, the status is skipped."
        if event.ongoing
        else "",
        "It's our own event." if p.my_event else "Someone else runs this event: share it, don't list it as ours.",
        f"Event picture: {'ready for upload_event_image' if p.image_path else 'none'}",
        f"Notes from Joe: {p.notes}" if p.notes.strip() else "",
        "Joe has just finished what you asked him to do here. Carry on from the start." if p.resumed_after_joe else "",
        "",
        "The event (from its own pages):",
        wrap_untrusted(
            "event details",
            json.dumps(event.model_dump(exclude={"image_url"}), ensure_ascii=False, indent=1)
            + "\nEvent links: "
            + " ".join(p.event_urls),
        ),
    ]
    return "\n".join(line for line in lines if line is not None and (line or line == ""))


def _signup_fallback(p: PlacePayload) -> str:
    return "this event type's email (below)" if p.event_type else "(none given: use a saved login, or ask_joe)"


def check_place(ctx: RunContext[JobDeps], result: PlaceResult) -> PlaceResult:
    if result.status in DONE_OK:
        if not result.url.startswith("http"):
            raise ModelRetry("Give the address of the live listing or post (open it first to check it's there).")
        visited = ctx.deps.browser.visited(ctx.deps.owner) if ctx.deps.browser else []
        if visited and normalize(result.url) not in {normalize(u) for u in visited}:
            # Verify after acting: the address must be one the browser really reached, not a guess.
            raise ModelRetry(
                f"You never opened {result.url} in the browser. Open the listing or post to check it's live, "
                "then finish with the address it shows. If it has no page of its own yet (waiting for approval), "
                "give the address of the page that says so."
            )
    return result


def _configure_post(agent: Any) -> None:
    agent.output_validator(check_place)


async def place_starting(store: Any, job: Any, browser: Any, settings: Any = None) -> str | None:
    ps = PromotionStore(store)
    target = ps.by_job(job.id)
    if target is None:
        return None
    if target["status"] == "needs_you":  # the day's wait ran out without Done
        ps.update(target["id"], status="skipped", note="Waited a day for you, so it was skipped. Retry it any time.")
        if browser is not None:
            await browser.release(f"login:{need_owner(target['id'])}")
        return "Waited a day for Joe; skipped."
    ps.update(target["id"], status="working")
    return None


async def place_finished(fin: Finish) -> None:
    ps = PromotionStore(fin.store)
    target = ps.by_job(fin.job.id)
    if target is None:
        return
    if fin.status == "done" and fin.output is not None:
        result = PlaceResult.model_validate(fin.output)
        note = result.note
        if to := fin.store.require(fin.job.id).payload.get("emailed_to"):  # from code, not the model's word
            asked = " asking them to list it" if target["kind"] == "listing" else ""
            note = f"Emailed {to}{asked}. {note}".strip()
            if target["kind"] == "outreach":
                result.status = "posted"
        ps.update(target["id"], status=result.status, result_url=result.url or None, note=note or None)
        if target["kind"] in PACED_KINDS and result.status == "posted":
            ps.keep_apart(ZoneInfo(fin.settings.store_timezone))
        if result.login_used and result.status in DONE_OK:
            from task_agent.accounts import AccountStore

            AccountStore(fin.store, fin.settings.path(fin.settings.profiles_dir)).mark_login_saved(result.login_used)
    elif fin.status == "failed":
        ps.update(target["id"], status="failed", note=(fin.error or "Failed")[:500])
    elif fin.status == "cancelled":
        if target["status"] != "skipped":
            ps.update(target["id"], status="skipped",
                      note=f"Moved on: {fin.need.reason}"[:500] if fin.need else "Cancelled.")  # fmt: skip
    elif fin.status == "queued":
        ps.update(target["id"], status="queued")
    elif fin.status == "needs_you" and fin.need is not None:
        asks = int(target["asks"] or 0) + 1
        if asks > MAX_ASKS:
            fin.store.cancel(fin.job.id)
            ps.update(target["id"], status="skipped", asks=asks,
                      note=f"Needed you more than {MAX_ASKS} times: {fin.need.reason}"[:500])  # fmt: skip
            return
        ps.update(
            target["id"], status="needs_you", asks=asks, need_site=fin.need.site, need_url=fin.need.url,
            need_reason=fin.need.reason, need_until=iso_utc(now_utc() + WAIT_FOR_JOE),
        )  # fmt: skip
        # Mark the payload so the restarted job knows Joe has been.
        fin.store.update_payload(fin.job.id, {"resumed_after_joe": True})


PROMOTE_EVENT = TaskSpec(
    type="promote_event",
    summary="Promote an event: find listing sites, groups and forums, then post it everywhere suitable",
    instructions=PLAN_INSTRUCTIONS,
    payload_model=PromotePayload,
    output_type=PromotionPlan,
    tools=(
        Tool(web_search, takes_ctx=True),
        Tool(fetch_page, takes_ctx=True),
        *b.tools((b.open_page, b.look, b.find_on_page, b.click, b.scroll, b.go_back, b.wait_for_page)),
    ),
    render_prompt=render_plan_prompt,
    configure=_configure_plan,
    prompt_field="brief",
    value_fields=(
        "event_type",
        "event_urls",
        "post_from",
        "tag",
        "signup_email",
        "my_event",
        "notes",
        "reuse_from",
    ),
    sample_values={
        "event_type": "comedy",
        "event_urls": "https://www.eventbrite.co.uk/e/example",
        "signup_email": "events@example.com",
        "my_event": "yes",
    },  # fmt: skip
    multiline_fields=("event_urls", "post_from", "tag", "notes"),
    prepare=prepare_plan,
    on_finish=plan_finished,
    history_processors=(b.keep_recent_pages,),
    max_steps=120,  # room to think of outreach angles and check each one
    max_minutes=60,
    uses_browser=True,
)

PROMOTE_POST = TaskSpec(
    type="promote_post",
    summary="Post an event in one place (made by a promotion)",
    instructions=POST_INSTRUCTIONS,
    payload_model=PlacePayload,
    output_type=PlaceResult,
    tools=(
        *b.tools(b.READ_TOOLS, b.ACT_TOOLS, b.LOGIN_TOOLS),
        Tool(web_search, takes_ctx=True),
        Tool(email_site, takes_ctx=True),
    ),
    render_prompt=render_post_prompt,
    configure=_configure_post,
    prompt_field="name",
    prepare=prepare_place,
    on_start=place_starting,
    on_finish=place_finished,
    history_processors=(b.keep_recent_pages,),
    max_steps=150,  # long sign-up forms take many steps; a stuck job stops early (tools.browser)
    max_minutes=60,
    uses_browser=True,
    waits_for_joe=False,
)
