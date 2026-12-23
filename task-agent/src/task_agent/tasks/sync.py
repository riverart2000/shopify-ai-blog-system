"""`sync_events`: put Joe's upcoming events from one page on his other event pages. The two boxes on the template say
which; they start with the pages in config/event-sync.json.

`prepare_sync` does what code can (task_agent.event_sync); the agent then adds the shows that are really missing, in
Joe's everyday Chrome, where he is logged in.
"""

from __future__ import annotations

import re
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, field_validator
from pydantic_ai import ModelRetry, RunContext

from task_agent import event_sync
from task_agent.db import now
from task_agent.guardrails import wrap_untrusted
from task_agent.promotion import download_image, normalize
from task_agent.tasks.base import JobDeps, TaskSpec
from task_agent.tools import browser as b

INSTRUCTIONS = """\
Your job: make sure each of Joe's shows is on each event page listed under "Pages to do". You work in Joe's own Chrome,
where he is logged in. Only use tabs you opened. Do the pages one at a time:

1. Open the page's address and look for the shows by date. A show with the same date and start time is already there,
   whatever its title or wording: never add it again. Look at everything upcoming (scroll, "see more") first.
2. If the site shows a log in page or button, don't try to log in: that page's status is needs_login. Go on to the next.
3. Add each missing show as that page's organiser: as the Facebook or LinkedIn page itself (never Joe's own profile),
   in that Meetup group, or from the account that runs the other shows there. If the site can
   copy or duplicate an earlier show, do that and change only the date and time: it keeps Joe's wording, picture,
   price and places. Otherwise create it with the details given, and upload_event_image for the picture.
   Times are UK time. A copy usually starts with the wrong date, often tomorrow's. To set it, click the date to open its
   calendar, click its "Next Month" button until the heading shows the right month and year, then click the button for
   the day. Arrow keys don't change the month. Never publish until the form shows the right date, start and end; if you
   can't get it right, leave without publishing.
4. Publish it, then open the new event and check the date and time on it. Its address goes in "added".

If the site says Joe's plan doesn't allow another event, or offers a trial or upgrade, close that and stop there: the
page's status is failed, with the limit in the note (unless its line under "Pages to do"
says otherwise). Don't try again another way.

Never change or delete an event that's already there, message or invite anyone, pay, boost, or change settings.
Never make up details. If a page can't be finished, its status is failed with the reason in the note; go on to the
next page. Finish with one entry for every page to do.
"""


class SiteResult(BaseModel):
    site: str = Field(description="The page's name exactly as given, e.g. Meetup")
    status: Literal["in_sync", "added", "needs_login", "failed"]
    added: list[str] = Field(default_factory=list, description="Address of each event you published")
    note: str = Field("", max_length=600)


class SyncResult(BaseModel):
    sites: list[SiteResult]


class SyncPayload(BaseModel):
    brief: str = Field(min_length=5, max_length=12_000)
    events_from: str = ""  # blank: the page in config/event-sync.json
    sync_to: list[str] = Field([], max_length=20)  # blank: the pages there
    event_type: str = ""
    # Worked out by prepare_sync, and saved with the job so a resumed run still has them.
    to_do: list[str] = []
    done: list[SiteResult] = []
    image_path: str = ""

    @field_validator("events_from", mode="before")
    @classmethod
    def _one_link(cls, value: Any) -> str:
        links = _links(value)
        if len(links) > 1:
            raise ValueError("give one link to get the events from")
        return links[0] if links else ""

    @field_validator("sync_to", mode="before")
    @classmethod
    def _each_link(cls, value: Any) -> list[str]:
        return _links(value)


def _links(value: Any) -> list[str]:
    """The links in a box, one per line. Anything else in it is an error, not something to skip quietly."""
    words = (" ".join(value) if isinstance(value, list) else str(value or "")).split()
    if wrong := [w for w in words if not re.match(r"https?://[^/\s]+\.[^/\s]+", w)]:
        raise ValueError(f"“{wrong[0]}” isn't a link (links start with https://)")
    return list(dict.fromkeys(words))


def template_choices() -> dict[str, dict[str, Any]]:
    """What the template's two boxes start with."""
    try:
        config = event_sync.load_config()
    except event_sync.EventSyncError:
        return {}  # running the task says what is wrong with the file
    return {"events_from": {"default": config.events_from}, "sync_to": {"default": "\n".join(config.sync_to)}}


async def prepare_sync(deps: JobDeps, payload: SyncPayload) -> str:
    config = event_sync.load_config()
    source = payload.events_from or config.events_from
    sites = event_sync.sites_for(payload.sync_to or config.sync_to, config.shop)
    tz = ZoneInfo(config.timezone)
    if deps.browser is None:
        raise event_sync.EventSyncError("This task needs your Chrome.")
    html = await event_sync.read_in_browser(deps.browser, deps.owner, source)
    shows = event_sync.source_shows(html, source, now())
    done: list[SiteResult] = []
    for site in sites:
        if site.kind != "shop":
            continue
        try:
            added, note = await event_sync.sync_shop(deps.http, config.shop, site.url, shows, tz)
            text = f"Tickets added: {'; '.join(added)}. {note}".strip() if added else note
            status = "failed" if note else "added" if added else "in_sync"
            done.append(SiteResult(site=site.name, status=status, note=text))
        except (event_sync.EventSyncError, httpx.HTTPError) as exc:  # the other pages can still be done
            done.append(SiteResult(site=site.name, status="failed", note=str(exc)[:600]))

    def day(show: event_sync.Show) -> str:
        return f"{show.start.astimezone(tz):%a %d %b %Y %H:%M}"

    pages = []
    for site in sites:
        if site.kind == "shop":
            continue
        ask = "check every show: " + "; ".join(map(day, shows))
        limit = config.monthly_limits.get(site.kind)
        if site.kind != "browser":
            try:
                listed = await event_sync.listed_starts(deps.http, site)
            except (event_sync.EventSyncError, httpx.HTTPError, ValueError):
                pass  # not readable from here today: the agent looks instead
            else:
                missing = [s for s in shows if s.start not in listed]
                if not missing:
                    done.append(SiteResult(site=site.name, status="in_sync"))
                    continue
                if limit is not None:
                    fits = event_sync.within_limit(missing, listed, limit, tz)
                    if not fits:
                        left_off = "; ".join(map(day, missing))
                        note = f"Left off, as your plan allows {limit} shows a month there: {left_off}"
                        done.append(SiteResult(site=site.name, status="in_sync", note=note[:600]))
                        continue
                    missing = fits
                ask = "missing: " + "; ".join(map(day, missing))
        if limit is not None:  # shows earlier in the month count too, and the page no longer lists those
            ask += (
                f". Joe's plan allows {limit} shows a month here, which is fine: if the site says the limit "
                "is reached, stop there with status in_sync (or added, if you published one), limit in note"
            )
        pages.append((site, ask))

    payload.event_type = config.event_type
    payload.to_do = [site.name for site, _ in pages]
    payload.done = done
    payload.image_path = await download_image(
        shows[0].image, deps.settings.path(deps.settings.db_path).parent / "sync" / str(deps.job_id)
    )
    if deps.store is not None:
        deps.store.update_payload(deps.job_id, payload.model_dump(mode="json", exclude={"brief"}))
    tickets = next((site.url for site in sites if site.kind == "shop"), "")
    details = "\n\n".join(
        f"{s.title}\nStarts: {day(s)} (UK time)\nEnds: {s.end.astimezone(tz):%a %d %b %Y %H:%M}\n"
        f"Venue: {s.venue}, {s.address}\nTickets: {tickets or s.url}\nEvent page: {s.url}\nAbout: {s.description}"
        for s in shows
    )
    to_do = "\n".join(f"- {site.name} ({site.url}): {ask}" for site, ask in pages) or "None: finish with no entries."
    return f"Pages to do:\n{to_do}\n\nThe shows:\n{wrap_untrusted(source, details)}"


def check_sync(ctx: RunContext[JobDeps], result: SyncResult) -> SyncResult:
    payload: SyncPayload = ctx.deps.payload
    names = [r.site for r in result.sites]
    if sorted(names) != sorted(payload.to_do):
        raise ModelRetry(f"Give exactly one entry for each of: {', '.join(payload.to_do) or 'no pages'}.")
    visited = {normalize(u) for u in ctx.deps.browser.visited(ctx.deps.owner)} if ctx.deps.browser else set()
    for entry in result.sites:
        if entry.status == "added" and not entry.added:
            raise ModelRetry(f"{entry.site}: give the address of each event you published.")
        if unseen := [u for u in entry.added if normalize(u) not in visited]:
            raise ModelRetry(f"You never opened {unseen[0]}. Open the new event and check its date, then finish.")
    return SyncResult(sites=[*payload.done, *result.sites])


def _configure(agent: Any) -> None:
    agent.output_validator(check_sync)


SYNC_EVENTS = TaskSpec(
    type="sync_events",
    summary="Copy upcoming events from one page to Joe's other event pages and shop tickets",
    instructions=INSTRUCTIONS,
    payload_model=SyncPayload,
    output_type=SyncResult,
    tools=b.tools(b.READ_TOOLS, b.ACT_TOOLS),
    render_prompt=lambda p: p.brief,
    configure=_configure,
    prompt_field="brief",
    value_fields=("events_from", "sync_to"),
    sample_values={"events_from": "https://example.com/events", "sync_to": "https://example.com/events"},
    multiline_fields=("sync_to",),
    prepare=prepare_sync,
    prepare_required=True,
    history_processors=(b.keep_recent_pages,),
    max_steps=200,  # one form can take 40 steps, and several pages may need one
    max_minutes=120,
    uses_browser=True,
    joes_chrome=True,
    waits_for_joe=False,
)
