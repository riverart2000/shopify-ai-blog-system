"""Event feeds: once a day, look at Joe's event pages (Luma, Meetup) and queue a promotion for each upcoming show
that has none yet. The same show on Luma and Meetup (same start time and event type) becomes one promotion with
both links. Settings: config/event-feeds.json (which pages, which event type, when it starts promoting)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from task_agent.config import ROOT
from task_agent.db import JobStore, now
from task_agent.tasks import TASKS
from task_agent.tasks.research import normalize_url
from task_agent.templates import TemplateError, TemplateStore

log = structlog.get_logger()

CREATED_BY = "event-feeds"
TEMPLATE_KEY = "promote-event"
LUMA_EVENTS = "https://api.lu.ma/user/profile/events"
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class EventFeedsError(ValueError):
    """Something Joe can fix in config/event-feeds.json. The message says what."""


class Feed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    kind: Literal["luma", "meetup"]
    source: str = Field(min_length=1)  # Luma: the username; Meetup: the group's events page
    event_type: str = Field(min_length=1)  # key of an event type (Settings page)
    always_include: list[str] = []  # links added to every promotion from this feed (shop page, Eventbrite series)


class FeedsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_hour: int = Field(ge=0, le=23)
    check_seconds: int = Field(ge=60)
    timezone: str
    start_days_before: int = Field(ge=0)  # a promotion starts this many days before the show
    look_ahead_days: int = Field(ge=1)  # shows further away are left for a later day
    feeds: list[Feed]


class Show(BaseModel):
    title: str
    start: datetime
    event_type: str
    urls: list[str]  # the show's own pages (one per feed it's on)
    extra: list[str] = []  # the feeds' always_include links


def load_config(path: Path | None = None) -> FeedsConfig:
    path = path or ROOT / "config" / "event-feeds.json"
    try:
        return FeedsConfig.model_validate_json(path.read_text())
    except OSError as exc:
        raise EventFeedsError(f"The event feeds file {path} can't be read ({type(exc).__name__}).") from exc
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise EventFeedsError(f"The event feeds file {path} needs fixing: {problems}") from exc


def _when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def luma_events(http: httpx.AsyncClient, username: str) -> list[tuple[str, datetime, str]]:
    """(name, start, link) for the upcoming events a Luma user hosts."""
    response = await http.get(LUMA_EVENTS, params={"username": username, "period": "future"})
    response.raise_for_status()
    found = []
    for entry in response.json().get("events_hosting") or []:
        event = entry.get("event") or {}
        if event.get("url") and event.get("start_at"):
            found.append((str(event.get("name") or ""), _when(event["start_at"]), f"https://luma.com/{event['url']}"))
    return found


async def meetup_events(http: httpx.AsyncClient, page: str) -> list[tuple[str, datetime, str]]:
    """(title, start, link) for a Meetup group's upcoming events, read from the page's own data."""
    response = await http.get(page)
    response.raise_for_status()
    match = _NEXT_DATA.search(response.text)
    if not match:
        raise ValueError("the Meetup page has no event data (its layout may have changed)")
    found: dict[str, tuple[str, datetime, str]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("eventUrl") and node.get("dateTime") and node.get("status") == "ACTIVE":
                link = str(node["eventUrl"])
                found[link] = (str(node.get("title") or ""), _when(str(node["dateTime"])), link)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(match.group(1)))
    return list(found.values())


async def upcoming_shows(config: FeedsConfig, http: httpx.AsyncClient, at: datetime) -> list[Show]:
    """Every upcoming show within look_ahead_days, the same show on several feeds merged by event type and time."""
    shows: dict[tuple[str, datetime], Show] = {}
    for feed in config.feeds:
        try:
            events = await (luma_events if feed.kind == "luma" else meetup_events)(http, feed.source)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("event_feeds.feed_failed", feed=feed.name, error=f"{type(exc).__name__}: {exc}")
            continue
        for name, start, link in events:
            if not at < start <= at + timedelta(days=config.look_ahead_days):
                continue
            show = shows.setdefault(
                (feed.event_type, start), Show(title=name, start=start, event_type=feed.event_type, urls=[])
            )
            show.urls.append(link)
            show.extra += [u for u in feed.always_include if u not in show.extra]
    return sorted(shows.values(), key=lambda s: s.start)


def promoted_links(store: JobStore) -> set[str]:
    """Every event link already in a promotion (queued, running, done or cancelled: Joe decided about those)."""
    with store._connect() as db:
        rows = db.execute("SELECT payload FROM agent_jobs WHERE type = 'promote_event'").fetchall()
    return {normalize_url(str(u)) for row in rows for u in (json.loads(row["payload"]).get("event_urls") or [])}


async def queue_new_shows(store: JobStore, http: httpx.AsyncClient, at: datetime | None = None,
                          config: FeedsConfig | None = None) -> list[int]:  # fmt: skip
    """Queue a promotion for each upcoming show none of whose own links is promoted yet. Returns the new jobs."""
    config = config or load_config()
    at = at or now()
    done = promoted_links(store)
    templates = TemplateStore(store)
    spec = TASKS["promote_event"]
    tz = ZoneInfo(config.timezone)
    queued = []
    for show in await upcoming_shows(config, http, at):
        if any(normalize_url(u) in done for u in show.urls):
            continue
        day = show.start.astimezone(tz)
        title = f"{show.title or 'Event'} {day.day} {day:%b %Y}"
        values = {
            "event_type": show.event_type,
            "event_urls": "\n".join(show.urls + show.extra),
            "my_event": "yes",
            "notes": "",
        }
        try:
            job_title, payload = templates.build_job(templates.get(TEMPLATE_KEY), values, title)
        except TemplateError as exc:
            log.warning("event_feeds.not_queued", show=title, error=str(exc))
            continue
        job_id, created = store.enqueue(
            spec.type, job_title, payload, spec.tool_names,
            run_at=max(at, show.start - timedelta(days=config.start_days_before)),
            created_by=CREATED_BY, template_key=TEMPLATE_KEY, template_values={**values, "_title": title},
            idempotency_key=f"feed:{show.event_type}:{show.start.isoformat()}",
        )  # fmt: skip
        if created:
            queued.append(job_id)
            log.info("event_feeds.queued", job_id=job_id, show=job_title)
    return queued
