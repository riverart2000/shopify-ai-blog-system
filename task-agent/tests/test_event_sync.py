"""Event sync: OpenComedy's shows against the shop and the other event pages. Adds only what's missing."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from pydantic_ai import ModelRetry
from pydantic_ai.models.function import FunctionModel

from task_agent import event_sync
from task_agent.event_feeds import LUMA_EVENTS
from task_agent.tasks import TASKS, sync
from task_agent.tasks.base import JobDeps
from task_agent.tasks.sync import SiteResult, SyncPayload, SyncResult, check_sync, prepare_sync
from task_agent.telegram.notify import sync_problems
from task_agent.templates import TemplateError, TemplateStore
from task_agent.worker import run_job

UK = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 23, tzinfo=UTC)
SOURCE = "https://opencomedy.test/venue"
SHOP = "https://shop.test/products/show"
MEETUP = "https://www.meetup.com/club/events/"
API = "https://shop.test/admin/api/2025-10/graphql.json"


def page(*events: dict) -> str:
    data = json.dumps([{"itemListElement": [{"item": e} for e in events]}])
    return f'<script type="application/ld+json">{data}</script>'


def show(day: str, **extra) -> dict:
    return {"@type": "ComedyEvent", "name": "Comedy", "startDate": f"{day}T16:00:00+00:00",
            "endDate": f"{day}T18:00:00+00:00", **extra}  # fmt: skip


THREE = page(show("2027-01-31"), show("2027-01-03"), show("2027-01-17"), show("2026-12-06"),
             show("2027-02-14", eventStatus="https://schema.org/EventCancelled"))  # fmt: skip


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "server.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE stores (id, myshopify_domain, client_id, client_secret)")
        db.execute("INSERT INTO stores VALUES ('s1', 'shop.test', 'id', 'secret')")
    value = event_sync.SyncConfig.model_validate({
        "event_type": "comedy", "timezone": "Europe/London", "events_from": SOURCE,
        "sync_to": [SHOP, "https://www.facebook.com/club/events", MEETUP, "https://luma.com/user/joe"],
        "shop": {"name": "Shop", "domain": "shop.test", "database": str(path), "store_id": "s1",
                 "api_version": "2025-10", "tickets_per_show": 10},
    })  # fmt: skip
    monkeypatch.setattr(event_sync, "load_config", lambda: value)
    monkeypatch.setattr(sync, "now", lambda: NOW)
    return value


def shopify(*titles: str, errors: list | None = None):
    """A mocked shop with these tickets. Returns the list its new tickets land in."""
    created: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "productVariantsBulkCreate" in body["query"]:
            created.extend(body["variables"]["variants"])
            return httpx.Response(200, json={"data": {"productVariantsBulkCreate": {"userErrors": errors or []}}})
        ticket = {"price": "5.00", "inventoryPolicy": "DENY", "taxable": True,
                  "inventoryItem": {"requiresShipping": False}}  # fmt: skip
        return httpx.Response(200, json={"data": {
            "productByHandle": {"id": "P", "options": [{"name": "Date & time"}],
                                "variants": {"nodes": [{"title": t, **ticket} for t in titles]}},
            "locations": {"nodes": [{"id": "L"}]},
        }})  # fmt: skip

    respx.post("https://shop.test/admin/oauth/access_token").respond(json={"access_token": "t"})
    respx.post(API).mock(side_effect=answer)
    return created


class Chrome:
    """Joe's Chrome, showing one page."""

    mode = "chrome"

    def __init__(self, html: str) -> None:
        self.html = html

    async def page(self, owner: str) -> Chrome:
        return self

    async def goto(self, url: str, **kwargs) -> None:
        assert url == SOURCE

    async def wait_for_timeout(self, ms: int) -> None: ...

    async def evaluate(self, js: str) -> str:
        return self.html

    async def release(self, owner: str) -> None: ...


def test_source_gives_upcoming_shows_in_order_and_never_an_empty_list():
    assert [s.start.day for s in event_sync.source_shows(THREE, SOURCE, NOW)] == [3, 17, 31]
    with pytest.raises(event_sync.EventSyncError, match="No upcoming events"):
        event_sync.source_shows("<html>new layout</html>", SOURCE, NOW)


@pytest.mark.parametrize(("start", "end", "name"), [
    ("2027-01-03T16:00+00:00", "2027-01-03T18:00+00:00", "3 January 2027, 4–6 pm GMT"),
    ("2027-07-04T18:30+00:00", "2027-07-04T20:00+00:00", "4 July 2027, 7:30–9 pm BST"),
    ("2027-01-03T11:00+00:00", "2027-01-03T13:00+00:00", "3 January 2027, 11 am–1 pm GMT"),
])  # fmt: skip
def test_ticket_names_match_the_shops(start, end, name):
    assert event_sync.ticket_name(event_sync.Show(title="x", start=start, end=end, url=""), UK) == name


@respx.mock
async def test_shop_gets_only_missing_dates_and_a_changed_time_is_reported(config):
    created = shopify("3 January 2027, 4–6 pm GMT", "17 January 2027, 7–9 pm GMT")
    shows = event_sync.source_shows(THREE, SOURCE, NOW)
    async with httpx.AsyncClient() as http:
        added, note = await event_sync.sync_shop(http, config.shop, SHOP, shows, UK)
    assert added == ["31 January 2027, 4–6 pm GMT"] and "17 January 2027, 7–9 pm" in note
    assert [v["optionValues"][0]["name"] for v in created] == added
    assert created[0]["price"] == "5.00" and created[0]["inventoryQuantities"][0]["availableQuantity"] == 10


@respx.mock
async def test_agent_only_gets_pages_with_something_to_do(config, settings):
    shopify("1 May 2020, 4–6 pm BST", errors=[{"message": "nope"}])
    events = [
        {"eventUrl": f"https://m/{d}", "dateTime": f"2027-01-{d}T16:00:00Z", "status": "ACTIVE"} for d in ("03", "17")
    ]
    respx.get(MEETUP).respond(text=f'<script id="__NEXT_DATA__">{json.dumps(events)}</script>')
    respx.get(url__startswith=LUMA_EVENTS).respond(json={"events_hosting": [
        {"event": {"name": "x", "url": d, "start_at": f"2027-01-{d}T16:00:00Z"}} for d in ("03", "17", "31")
    ]})  # fmt: skip
    payload = SyncPayload(brief="Sync my shows")
    async with httpx.AsyncClient() as http:
        deps = JobDeps(1, settings, http, payload=payload, browser=Chrome(THREE))
        text = await prepare_sync(deps, payload)
    assert payload.to_do == ["Facebook", "Meetup"]
    assert "missing: Sun 31 Jan 2027 16:00" in text and "luma.com" not in text
    # A shop that refuses is reported, and doesn't stop the other pages.
    assert [(d.site, d.status) for d in payload.done] == [("Shop", "failed"), ("Luma", "in_sync")]


@respx.mock
@pytest.mark.parametrize(("listed", "to_do"), [(("03", "17"), None), (("03",), "Sun 17 Jan 2027 16:00")])
async def test_a_full_month_is_not_a_problem(config, settings, listed, to_do):
    config.monthly_limits = {"meetup": 2}
    events = [{"eventUrl": d, "dateTime": f"2027-01-{d}T16:00:00Z", "status": "ACTIVE"} for d in listed]
    respx.get(MEETUP).respond(text=f'<script id="__NEXT_DATA__">{json.dumps(events)}</script>')
    payload = SyncPayload(brief="Sync my shows", sync_to=MEETUP)
    async with httpx.AsyncClient() as http:
        text = await prepare_sync(JobDeps(1, settings, http, payload=payload, browser=Chrome(THREE)), payload)
    if to_do:
        assert payload.to_do == ["Meetup"] and f"missing: {to_do}. Joe's plan allows 2" in text
    else:
        assert payload.to_do == [] and payload.done[0].status == "in_sync"
        assert "Sun 31 Jan 2027" in payload.done[0].note
        assert sync_problems({"sites": [payload.done[0].model_dump()]}) == ""


def test_result_must_cover_every_page_and_only_name_opened_events():
    payload = SyncPayload(brief="Sync my shows", to_do=["Meetup"], done=[SiteResult(site="Luma", status="in_sync")])
    browser = SimpleNamespace(visited=lambda owner: ["https://www.meetup.com/club/events/9/"])
    ctx = SimpleNamespace(deps=SimpleNamespace(payload=payload, browser=browser, owner="job:1"))

    def result(url: str) -> SyncResult:
        return SyncResult(sites=[SiteResult(site="Meetup", status="added", added=[url])])

    with pytest.raises(ModelRetry, match="exactly one entry"):
        check_sync(ctx, SyncResult(sites=[]))
    with pytest.raises(ModelRetry, match="never opened"):
        check_sync(ctx, result("https://www.meetup.com/club/events/8/"))
    done = check_sync(ctx, result("https://www.meetup.com/club/events/9/"))
    assert [s.site for s in done.sites] == ["Luma", "Meetup"]


async def test_unreadable_source_fails_the_job_before_the_agent_starts(config, settings, store):
    spec = TASKS["sync_events"]
    store.enqueue(spec.type, "Sync", {"brief": "Sync my shows"}, spec.tool_names)

    def never(messages, info):
        raise AssertionError("the agent must not run")

    job = store.claim_next()
    assert await run_job(job, store, settings, FunctionModel(never), browser=Chrome("blocked")) == "failed"
    assert "No upcoming events" in store.require(job.id).error


def test_the_two_boxes_choose_the_pages(config, store):
    template = TemplateStore(store).get("sync-events")
    fields = {f["name"]: f for f in template.to_dict(extras=sync.template_choices())["fields"]}
    assert fields["events_from"]["default"] == SOURCE and fields["sync_to"]["default"].split("\n") == config.sync_to
    assert fields["sync_to"]["multiline"]
    build = TemplateStore(store).build_job
    _, payload = build(template, {"events_from": SOURCE, "sync_to": "https://a.com/x\nhttps://b.com/y"})
    assert payload["events_from"] == SOURCE and payload["sync_to"] == ["https://a.com/x", "https://b.com/y"]
    for bad in ({"sync_to": "Facebook"}, {"events_from": "https://a.com https://b.com"}):
        with pytest.raises(TemplateError):
            build(template, bad)


@respx.mock
async def test_only_the_chosen_pages_are_synced(config, settings):
    created = shopify("1 May 2020, 4–6 pm BST")
    payload = SyncPayload(brief="Sync my shows", sync_to="https://www.facebook.com/other/events")
    async with httpx.AsyncClient() as http:
        await prepare_sync(JobDeps(1, settings, http, payload=payload, browser=Chrome(THREE)), payload)
    assert payload.to_do == ["Facebook"] and payload.done == [] and created == []  # the shop wasn't chosen
