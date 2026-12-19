"""Event feeds: new shows on Luma and Meetup become one promotion each, started ahead of the show, never twice."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import respx

from task_agent import event_feeds
from task_agent.event_feeds import LUMA_EVENTS, FeedsConfig

MEETUP = "https://www.meetup.com/global-comedy-club/events/"
SHOP = "https://bioluxelab.com/products/lyceum-tavern-comedy-show"
CONFIG = FeedsConfig.model_validate({
    "check_hour": 9, "check_seconds": 900, "timezone": "Europe/London", "start_days_before": 12, "look_ahead_days": 60,
    "feeds": [
        {"name": "Luma", "kind": "luma", "source": "joebainscomedy", "event_type": "comedy", "always_include": [SHOP]},
        {"name": "Meetup", "kind": "meetup", "source": MEETUP, "event_type": "comedy", "always_include": []},
    ],
})  # fmt: skip
NOW = datetime(2026, 12, 19, 10, tzinfo=UTC)


def luma(*events):
    return {"events_hosting": [{"event": {"name": "Comedy Show", "start_at": s, "url": u}} for s, u in events]}


def meetup(*events):
    nodes = [{"title": "Comedy Show", "dateTime": s, "eventUrl": u, "status": st} for s, u, st in events]
    data = {"props": {"pageProps": {"group": {"events": {"edges": [{"node": n} for n in nodes]}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


async def run(store, at=NOW):
    async with httpx.AsyncClient() as http:
        return await event_feeds.queue_new_shows(store, http, at, CONFIG)


@respx.mock
async def test_new_shows_are_queued_once_merged_and_started_ahead(store):
    respx.get(LUMA_EVENTS).mock(return_value=httpx.Response(200, json=luma(
        ("2027-01-03T16:00:00.000Z", "aaa"), ("2027-01-17T16:00:00.000Z", "bbb"), ("2027-04-01T16:00:00.000Z", "far"),
    )))  # fmt: skip
    respx.get(MEETUP).mock(return_value=httpx.Response(200, text=meetup(
        ("2027-01-03T16:00:00Z", "https://www.meetup.com/global-comedy-club/events/1/", "ACTIVE"),
        ("2026-12-06T16:00:00Z", "https://www.meetup.com/global-comedy-club/events/0/", "PAST"),
    )))  # fmt: skip
    # The 17 Jan show was already promoted by hand: it's left alone.
    store.enqueue("promote_event", "by hand", {"event_urls": ["https://luma.com/bbb"]}, [])

    queued = await run(store)
    assert len(queued) == 1  # 3 Jan only: 17 Jan done already, April is beyond look_ahead_days
    job = store.get(queued[0])
    assert job.payload["event_urls"] == [
        "https://luma.com/aaa", "https://www.meetup.com/global-comedy-club/events/1/", SHOP,
    ]  # the same show on both pages is one promotion  # fmt: skip
    assert job.payload["event_type"] == "comedy" and job.payload["my_event"] is True
    assert job.created_by == "event-feeds" and job.title.endswith("3 Jan 2027")
    assert job.run_at.startswith("2026-12-22")  # 12 days before the show

    assert await run(store) == []  # the next check queues nothing twice


@respx.mock
async def test_a_broken_feed_doesnt_stop_the_others(store):
    respx.get(LUMA_EVENTS).mock(return_value=httpx.Response(500))
    respx.get(MEETUP).mock(return_value=httpx.Response(200, text=meetup(
        ("2026-12-21T16:00:00Z", "https://www.meetup.com/global-comedy-club/events/2/", "ACTIVE"),
    )))  # fmt: skip
    queued = await run(store)
    assert len(queued) == 1
    assert store.get(queued[0]).run_at <= NOW.isoformat()  # a show in 2 days starts now
