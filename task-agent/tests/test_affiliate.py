"""Affiliate links: the settings file, the notebook (links, notes, actions, results, places), the ceiling, the
schedule, the agent's mailbox and its own logins. No real Keychain, inbox, browser or internet."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from task_agent import affiliate
from task_agent.accounts import AFFILIATE_SCOPE, AccountStore
from task_agent.affiliate import (
    AffiliateError,
    AffiliateMailbox,
    AffiliateStore,
    link_urls,
    load_config,
    normalize_link,
)
from task_agent.api import AppContext, create_app
from task_agent.db import iso
from task_agent.event_types import EventTypeStore
from task_agent.keychain import get_secret
from task_agent.tools import browser as b

LONDON = ZoneInfo("Europe/London")
LINK = "https://example.com/r/abc"
EXAMPLE = {
    "brand_store_id": "example-brand",
    "frequencies": {"every day": 1, "every other day": 2, "every week": 7},
    "default_frequency": "every day",
    "run_hour": 7,
    "check_seconds": 300,
    "ceiling_per_profile_per_day": 1,
    "max_new_signups_per_run": 1,
    "notebook_chars": 24000,
    "recent_actions": 30,
    "ad_labels": {"default": "#ad"},
    "ad_label_position": "start",
    "excluded_providers": ["reddit"],
    "unticked_providers": ["instagram"],
    "planner": {"max_steps": 60, "max_minutes": 45},
    "poster": {"max_steps": 150, "max_minutes": 60},
    "engine_timeout_seconds": 240,
    "post_numbers": ["views", "likes", "comments"],
    "signup_name": "Sam Example",
    "inbox_minutes": 45,
    "inbox_messages": 7,
}
MAILBOX = {"address": "agent@example.com", "imap_host": "imap.example.com", "imap_port": 993}


def write_config(tmp_path, values: dict):
    path = tmp_path / "affiliate.json"
    path.write_text(json.dumps(values))
    return path


@pytest.fixture
def config(tmp_path):
    return load_config(write_config(tmp_path, EXAMPLE))


@pytest.fixture
def links(store, config) -> AffiliateStore:
    return AffiliateStore(store, config, LONDON)


@pytest.fixture
def accounts(store, settings) -> AccountStore:
    return AccountStore(store, settings.path(settings.profiles_dir))


def deps_for(store, accounts, **payload):
    return SimpleNamespace(
        deps=SimpleNamespace(
            store=store, accounts=accounts, payload=SimpleNamespace(**payload), browser=None, owner="job:1"
        )
    )


def set_runs(store, link_id: int, *, last_run: datetime | None, next_run: datetime) -> None:
    with store._connect() as db:
        db.execute(
            "UPDATE affiliate_links SET last_run = ?, next_run = ? WHERE id = ?",
            (iso(last_run) if last_run else None, iso(next_run), link_id),
        )


# ── settings file ───────────────────────────────────────────────────────────


def test_config_missing_names_the_file(tmp_path):
    with pytest.raises(AffiliateError, match="affiliate.json"):
        load_config(tmp_path / "affiliate.json")
    without = {k: v for k, v in EXAMPLE.items() if k != "run_hour"}
    with pytest.raises(AffiliateError, match=r"affiliate\.json.*run_hour"):
        load_config(write_config(tmp_path, without))
    with pytest.raises(AffiliateError, match=r"affiliate\.json.*ad_labels"):
        load_config(write_config(tmp_path, {**EXAMPLE, "ad_labels": {"threads": "#ad"}}))


def test_config_rejects_unknown_key(tmp_path):
    with pytest.raises(AffiliateError, match=r"affiliate\.json.*surprise"):
        load_config(write_config(tmp_path, {**EXAMPLE, "surprise": 1}))
    with pytest.raises(AffiliateError, match="run_hour"):
        load_config(write_config(tmp_path, {**EXAMPLE, "run_hour": "7"}))
    shipped = load_config()  # the file in task-agent/config
    assert shipped.brand_store_id == "joebains" and shipped.frequencies["every week"] == 7
    assert shipped.default_frequency in shipped.frequencies


def test_config_needs_the_default_frequency_and_inbox_settings(tmp_path):
    with pytest.raises(AffiliateError, match=r"default_frequency.*one of"):
        load_config(write_config(tmp_path, {**EXAMPLE, "default_frequency": "hourly"}))
    for key in ("default_frequency", "inbox_minutes", "inbox_messages"):
        with pytest.raises(AffiliateError, match=key):  # required: nothing in code stands in for it
            load_config(write_config(tmp_path, {k: v for k, v in EXAMPLE.items() if k != key}))
    for key in ("inbox_minutes", "inbox_messages"):
        with pytest.raises(AffiliateError, match=key):
            load_config(write_config(tmp_path, {**EXAMPLE, key: 0}))


# ── links ───────────────────────────────────────────────────────────────────


def test_same_link_one_row(links):
    assert normalize_link("HTTPS://Example.COM/r/abc/?x=1&y=2") == "https://example.com/r/abc?x=1&y=2"
    first = links.upsert_link(LINK, how_often="every day", profiles=["ch1"])
    again = links.upsert_link("https://Example.com/r/abc/", how_often="every day", profiles=["ch1"])
    assert again["id"] == first["id"] and len(links.list_links()) == 1
    assert again["link"] == "https://Example.com/r/abc/"  # what Joe typed is what gets posted
    assert links.find_link("HTTPS://EXAMPLE.COM/r/abc")["id"] == first["id"]

    one = links.upsert_link(LINK + "?ref=1", how_often="every day", profiles=[])
    two = links.upsert_link(LINK + "?ref=2", how_often="every day", profiles=[])
    assert len({first["id"], one["id"], two["id"]}) == 3
    assert one["link"] == LINK + "?ref=1" and one["profiles"] == []
    assert set(link_urls(links.store)) == {"https://Example.com/r/abc/", LINK + "?ref=1", LINK + "?ref=2"}

    with pytest.raises(AffiliateError, match="https://"):
        links.upsert_link("example.com/r/abc", how_often="every day", profiles=[])
    with pytest.raises(AffiliateError, match="every hour"):
        links.upsert_link(LINK, how_often="every hour", profiles=[])


def test_requeue_reactivates_and_updates(links):
    link = links.upsert_link(LINK, about="Old", how_often="every day", profiles=["ch1"])
    assert link["status"] == "active" and link["last_run"] is None
    assert link["next_run"] > iso(datetime.now(UTC))  # the run that made it is the first one

    links.set_status(link["id"], "paused", "Joe paused it")
    assert links.get_link(link["id"])["status_reason"] == "Joe paused it"
    kept = links.upsert_link(LINK, about="New", how_often="every week", profiles=["ch2"], update=False)
    assert (kept["about"], kept["how_often"], kept["profiles"], kept["status"]) == (
        "Old", "every day", ["ch1"], "paused",
    )  # fmt: skip

    back = links.upsert_link(
        LINK, about="New", my_experience="Paid me twice", how_often="every week", profiles=["ch2", "ch3"]
    )
    assert (back["about"], back["my_experience"], back["how_often"], back["profiles"]) == (
        "New", "Paid me twice", "every week", ["ch2", "ch3"],
    )  # fmt: skip
    assert back["status"] == "active" and back["status_reason"] == ""

    links.set_how_often(link["id"], "every other day")
    assert links.get_link(link["id"])["how_often"] == "every other day"
    with pytest.raises(AffiliateError):
        links.set_how_often(link["id"], "hourly")
    with pytest.raises(AffiliateError):
        links.set_status(link["id"], "gone")
    with pytest.raises(LookupError):
        links.get_link(999)


# ── the ceiling ─────────────────────────────────────────────────────────────


def test_ceiling_counts_every_link(links):
    day = date(2026, 1, 10)
    one = links.upsert_link(LINK + "?a=1", how_often="every day", profiles=["ch1", "ch2"])
    two = links.upsert_link(LINK + "?a=2", how_often="every day", profiles=["ch1"])
    links.add_action(one["id"], 1, kind="post", channel_id="ch1", text="A", scheduled_for=day, status="scheduled")

    assert links.taken(day) == {"ch1": 1}
    assert links.free_profiles(two, day) == []
    assert links.free_profiles(one, day) == ["ch2"]
    assert links.free_profiles(two, day + timedelta(days=1)) == ["ch1"]


def test_free_profiles_ignores_only_dropped_posts(links):
    day = date(2026, 1, 10)
    link = links.upsert_link(LINK, how_often="every day", profiles=["ch1", "ch2"])
    links.add_action(link["id"], 1, kind="post", channel_id="ch1", scheduled_for=day, status="dropped", note="Too long")
    failed = links.add_action(link["id"], 1, kind="post", channel_id="ch2", scheduled_for=day, status="failed")
    links.add_action(link["id"], 1, kind="listing", place_id=None, scheduled_for=day, status="posted")
    # A failed post keeps its day: the Social Engine may try it again and publish it that same day.
    assert links.free_profiles(link, day) == ["ch1"] and links.taken(day) == {"ch2": 1}

    links.update_action(failed, status="published", post_id="p1", metrics=[{"likes": 3}])
    assert links.free_profiles(link, day) == ["ch1"]
    assert links.actions(link["id"])[1]["metrics"] == [{"likes": 3}]

    # A post with no date counts on the day it was recorded.
    links.add_action(link["id"], 2, kind="post", channel_id="ch1", status="scheduled", post_id="p2")
    assert links.taken(datetime.now(LONDON).date()) == {"ch1": 1}
    assert [a["post_id"] for a in links.open_post_actions(link["id"])] == ["p2"]
    assert links.has_actions(2) and not links.has_actions(3)
    with pytest.raises(AffiliateError):
        links.update_action(failed, colour="red")
    with pytest.raises(AffiliateError):
        links.add_action(link["id"], 1, kind="post", status="sent")


# ── the schedule ────────────────────────────────────────────────────────────


def test_due_links_longest_waiting_first(store, links):
    now = datetime(2026, 1, 10, 8, 0, tzinfo=UTC)
    ids = {
        name: links.upsert_link(f"{LINK}?n={name}", how_often="every day", profiles=[])["id"]
        for name in ("recent", "waiting", "never", "later", "paused")
    }
    set_runs(store, ids["recent"], last_run=now - timedelta(days=1), next_run=now - timedelta(hours=1))
    set_runs(store, ids["waiting"], last_run=now - timedelta(days=5), next_run=now - timedelta(hours=1))
    set_runs(store, ids["never"], last_run=None, next_run=now)
    set_runs(store, ids["later"], last_run=now - timedelta(days=9), next_run=now + timedelta(minutes=1))
    set_runs(store, ids["paused"], last_run=None, next_run=now - timedelta(days=1))
    links.set_status(ids["paused"], "paused")

    assert [link["id"] for link in links.due_links(now)] == [ids["never"], ids["waiting"], ids["recent"]]


def test_finish_run_ok_and_not_ok(links):
    assert links.next_run("every day", date(2026, 1, 10)) == datetime(2026, 1, 11, 7, 0, tzinfo=UTC)
    link = links.upsert_link(LINK, how_often="every week", profiles=[])

    links.finish_run(link["id"], ok=False, today=date(2026, 3, 28))  # the clocks go forward on the 29th
    after = links.get_link(link["id"])
    assert after["next_run"] == "2026-03-29T06:00:00+00:00" and after["last_run"] is None

    links.finish_run(link["id"], ok=True, today=date(2026, 3, 25))
    after = links.get_link(link["id"])
    assert after["next_run"] == "2026-04-01T06:00:00+00:00"  # 07:00 in London, a week on
    assert after["last_run"] is not None


# ── the notebook ────────────────────────────────────────────────────────────


def test_weekly_summary_empty_and_filled(links):
    since = datetime.now(UTC) - timedelta(days=7)
    assert links.weekly_summary(since) == ""

    link = links.upsert_link(LINK, how_often="every day", profiles=["ch1"])
    links.save_brief(link["id"], {"offer": "£10 each"}, "Example Rewards")
    links.save_offer_text(link["id"], "Get £10 when you join.")
    quiet = links.add_action(link["id"], 1, kind="post", channel_id="ch1", text="A quiet one", status="published")
    liked = "The one people liked"
    best = links.add_action(link["id"], 1, kind="post", channel_id="ch1", text=liked, status="published")
    links.update_action(quiet, metrics=[{"likes": 1}])
    links.update_action(best, metrics=[{"likes": 4, "comments": 2}])
    links.add_action(link["id"], 1, kind="post", channel_id="ch1", text="Never went out", status="dropped")
    place = links.upsert_place("https://codes.example.org/", "Codes Hub", "Referral links welcome")
    assert links.upsert_place("https://codes.example.org", "", "")["id"] == place["id"]
    links.add_action(link["id"], 1, kind="listing", place_id=place["id"], status="needs_you", note="Phone code")
    links.update_place(place["id"], has_account=True)
    assert links.places()[0]["has_account"] is True and links.places()[0]["name"] == "Codes Hub"
    today = datetime.now(LONDON).date()
    links.add_result(link["id"], today - timedelta(days=10), 2, 0)
    links.add_result(link["id"], today, 4, 1)
    links.add_result(link["id"], today, 5, 1)  # read again the same day: one row
    assert [r["referrals"] for r in links.results(link["id"])] == [2, 5]

    links.add_note(link["id"], 1, "learned", "Short posts do better")
    links.add_note(link["id"], 1, "next", "Try a question")
    links.add_note(link["id"], 2, "next", "Try a story")
    notice = links.add_note(link["id"], 2, "notice", "The offer has ended.")
    assert [n["text"] for n in links.notes(link["id"], "next", limit=1)] == ["Try a story"]
    assert len(links.notes(link["id"])) == 4
    assert [n["id"] for n in links.unsent_notices()] == [notice]
    links.mark_notice_sent(notice)
    assert links.unsent_notices() == []

    other = links.upsert_link(LINK + "?b=2", how_often="every week", profiles=[])
    links.set_status(other["id"], "paused", "The terms don't allow public sharing")

    listed = {row["id"]: row for row in links.list_links()}
    assert (listed[link["id"]]["programme"], listed[link["id"]]["referrals"]) == ("Example Rewards", 5)
    assert (listed[link["id"]]["paid_referrals"], listed[link["id"]]["posts"]) == (1, 2)
    assert listed[link["id"]]["listings"] == 0 and listed[other["id"]]["referrals"] is None
    assert links.get_link(link["id"])["brief"] == {"offer": "£10 each"}

    text = links.weekly_summary(since)
    assert "Example Rewards" in text and "2 posts" in text
    assert "The one people liked" in text and "A quiet one" not in text and "Never went out" not in text
    assert "3 new sign-ups" in text
    assert "Codes Hub" in text and "Phone code" in text
    assert LINK + "?b=2" in text and "The terms don't allow public sharing" in text


# ── the mailbox ─────────────────────────────────────────────────────────────


def test_mailbox_password_only_in_keychain(store):
    mailbox = AffiliateMailbox(store)
    assert mailbox.get() == {
        "address": "", "imap_host": "", "imap_port": None, "imap_username": "", "has_password": False,
    }  # fmt: skip
    saved = mailbox.save(MAILBOX, password="s3cret-token")
    assert saved == {**MAILBOX, "imap_username": "", "has_password": True}
    assert get_secret("affiliate:imap") == "s3cret-token"
    assert "s3cret-token" not in json.dumps(store.setting_overrides())
    assert "s3cret-token" not in store.path.read_bytes().decode("latin-1")

    assert mailbox.save({**MAILBOX, "imap_port": "1993"})["imap_port"] == 1993  # "" keeps the saved password
    assert get_secret("affiliate:imap") == "s3cret-token"
    with pytest.raises(AffiliateError, match="address"):
        mailbox.save({**MAILBOX, "address": "not-an-address"})
    with pytest.raises(AffiliateError, match="port"):
        mailbox.save({**MAILBOX, "imap_port": "imap"})


async def test_check_inbox_without_mailbox(store, accounts, config, monkeypatch):
    monkeypatch.setattr(affiliate, "load_config", lambda path=None: config)
    out = await b.check_inbox(deps_for(store, accounts, login_scope=AFFILIATE_SCOPE), "Codes Hub")  # type: ignore[arg-type]
    assert "isn't set up" in out and "ask_joe" in out
    with pytest.raises(AffiliateError, match="isn't set up"):
        await AffiliateMailbox(store).recent(config.inbox_minutes, config.inbox_messages)


async def test_check_inbox_reads_the_affiliate_mailbox(store, accounts, config, monkeypatch):
    monkeypatch.setattr(affiliate, "load_config", lambda path=None: config)
    AffiliateMailbox(store).save(MAILBOX, password="s3cret-token")
    seen = {}

    def fake_fetch(kind, password, minutes, limit):
        seen.update(kind, password=password, minutes=minutes, limit=limit)
        return [
            {
                "from": "Codes Hub <hello@codeshub.example>", "from_address": "hello@codeshub.example",
                "subject": "Confirm your Codes Hub account", "received": datetime.now(UTC),
                "text": "Your code: 482913. https://codeshub.example/verify?t=1 https://other.example/login",
            },
            {
                "from": "Bank <no-reply@bank.example>", "from_address": "no-reply@bank.example",
                "subject": "Your statement", "received": datetime.now(UTC), "text": "Code 111222",
            },
        ]  # fmt: skip

    monkeypatch.setattr(affiliate, "fetch_recent", fake_fetch)
    out = await b.check_inbox(deps_for(store, accounts, login_scope=AFFILIATE_SCOPE), "Codes Hub")  # type: ignore[arg-type]
    assert "482913" in out and "https://codeshub.example/verify?t=1" in out
    assert "other.example" not in out and "111222" not in out and "statement" not in out
    assert (seen["imap_host"], seen["email"]) == ("imap.example.com", "agent@example.com")
    assert seen["password"] == "s3cret-token"
    assert (seen["minutes"], seen["limit"]) == (45, 7)  # how far back and how many: the settings file's, not code's
    nothing = await b.check_inbox(deps_for(store, accounts, login_scope=AFFILIATE_SCOPE), "Refer Mate")  # type: ignore[arg-type]
    assert "No email from Refer Mate in the last 45 minutes" in nothing


# ── logins and the browser ──────────────────────────────────────────────────


async def test_affiliate_logins_are_separate(store, accounts):
    accounts.save(label="Facebook", login_url="https://www.facebook.com/login", username="joe", password="fb")
    accounts.save(label="Meetup", login_url="https://www.meetup.com/login/", username="c@x.com", password="m",
                  event_type="comedy")  # fmt: skip
    own = accounts.save(label="Codes Hub", login_url="https://codeshub.example/login", username="agent@example.com",
                        password="c", event_type=AFFILIATE_SCOPE)  # fmt: skip
    assert (own["event_type"], own["event_type_name"]) == (AFFILIATE_SCOPE, "Affiliate")

    affiliate_job = deps_for(store, accounts, login_scope=AFFILIATE_SCOPE)
    listed = await b.saved_logins(affiliate_job)  # type: ignore[arg-type]
    assert own["site"] in listed and "facebook" in listed and "meetup-comedy" not in listed
    refused = await b.type_saved_login(affiliate_job, "e1", "meetup-comedy", "password")  # type: ignore[arg-type]
    assert "belongs to" in refused

    for payload in ({"event_type": "comedy"}, {"event_type": ""}, {}):  # an event job, with or without a type
        event_job = deps_for(store, accounts, **payload)
        listed = await b.saved_logins(event_job)  # type: ignore[arg-type]
        assert "facebook" in listed and own["site"] not in listed
        refused = await b.type_saved_login(event_job, "e1", own["site"], "password")  # type: ignore[arg-type]
        assert "belongs to" in refused

    made = await b.save_new_login(affiliate_job, "Refer Mate", "https://refermate.example/login", "agent@example.com")  # type: ignore[arg-type]
    assert "Saved" in made
    new = next(a for a in accounts.list() if a["label"] == "Refer Mate")
    assert new["event_type"] == AFFILIATE_SCOPE and new["has_password"]
    assert [a["label"] for a in accounts.list(event_type=AFFILIATE_SCOPE)] == ["Codes Hub", "Facebook", "Refer Mate"]
    # An event type called "Affiliate" gets another key, so it can't reach these logins.
    assert EventTypeStore(store).save({"name": "Affiliate"})["key"] == "affiliate-2"


async def test_hand_over_prefills_only_a_login_the_job_may_use(store, accounts, monkeypatch):
    """Two logins for one site: the page handed to Joe is filled with the job's own, never another scope's."""
    from task_agent import worker

    accounts.save(label="Meetup", login_url="https://www.meetup.com/login/", username="comedy@x.com", password="m",
                  event_type="comedy")  # fmt: skip
    filled: list[str] = []

    async def prefill(page, username: str, password: str) -> None:
        filled.append(username)

    class Reopened:
        async def hand_over(self, src: str, dst: str, url: str):
            return SimpleNamespace(url=url), False  # the tab had to be opened again

    monkeypatch.setattr(worker, "prefill", prefill)
    need = b.NeedsJoe("Meetup", "https://www.meetup.com/login/", "Log in")
    job = SimpleNamespace(id=1)

    async def hand(**payload: str) -> list[str]:
        filled.clear()
        await worker.hand_to_joe(Reopened(), deps_for(store, accounts, **payload).deps, job, store, need)  # type: ignore[arg-type]
        return list(filled)

    assert await hand(login_scope=AFFILIATE_SCOPE) == []  # an event type's login is not an affiliate job's
    assert await hand(event_type="comedy") == ["comedy@x.com"]
    accounts.save(label="Meetup (agent)", login_url="https://www.meetup.com/login/", username="agent@example.com",
                  password="a", event_type=AFFILIATE_SCOPE)  # fmt: skip
    assert await hand(login_scope=AFFILIATE_SCOPE) == ["agent@example.com"]
    assert await hand(event_type="comedy") == ["comedy@x.com"] and await hand(event_type="talks") == []


OWN_SPELLINGS = (
    "https://Example.com/r/abc?x=1", "https://example.com/r/abc/?x=1", "https://example.com/r/abc?x=1#top",
    "http://example.com/r/abc?x=1", "https://www.example.com/r/abc?x=1", "https://example.com/r/abc?x=1&utm=1",
    "https://example.com/r/abc?y=2&x=1", "https://example.com/r/abc?x=1&", "https://example.com/r/abc",
    "https://example.com/r/zzz",
)  # fmt: skip


async def test_never_open_refuses_own_link_in_any_spelling(store, accounts, links):
    assert b.OWN_LINK == "That is one of Joe's own referral links. Never open it; signing up through it is fraud."
    # The job's own link (not in the notebook yet), and another of Joe's whatever its status.
    job = deps_for(store, accounts, login_scope=AFFILIATE_SCOPE, link=LINK + "?x=1&y=2")
    links.set_status(links.upsert_link("https://example.com/r/zzz/", how_often="every day", profiles=[])["id"], "ended")
    for url in OWN_SPELLINGS:
        out = await b.open_page(job, url)  # type: ignore[arg-type]  (no browser here: it must refuse before opening)
        assert out == f"[Refused: {b.OWN_LINK}]", url
        assert "fraud" in await b._off_limits(job.deps, url)  # type: ignore[arg-type]  (where a click or redirect led)
    for url in ("https://example.com/r/abcd", "https://example.com/terms", "https://other.example/r/abc"):
        assert b._own_link(job.deps, url) == "", url  # type: ignore[arg-type]
    assert b._own_link(deps_for(store, accounts, event_type="comedy").deps, LINK) == ""  # type: ignore[arg-type]


class OnPage:
    """A browser whose one page is at `url`."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def page(self, owner: str) -> SimpleNamespace:
        return SimpleNamespace(url=self.url)


async def test_no_typing_or_logging_in_on_the_site_of_an_own_link(store, accounts, links):
    """A click can land on the programme's sign-up page through a redirect: nothing is filled in or sent there."""
    links.upsert_link(LINK + "?x=1", how_often="every day", profiles=[])

    def on(page_url: str, place: str = "https://refercodes.example/add", **payload: str):
        ctx = deps_for(store, accounts, **{"login_scope": AFFILIATE_SCOPE, "url": place, **payload})
        ctx.deps.browser = OnPage(page_url)
        return ctx

    landed, refused = on("https://www.example.com/signup?ref=abc"), f"[Refused: {b.OWN_LINK}]"
    assert await b.type_text(landed, "e1", "Sam Example") == refused  # type: ignore[arg-type]
    assert await b.choose_option(landed, "e1", "United Kingdom") == refused  # type: ignore[arg-type]
    assert await b.set_checkbox(landed, "e1") == refused  # type: ignore[arg-type]
    assert await b.press_key(landed, "Enter") == refused  # type: ignore[arg-type]
    assert await b.upload_event_image(landed, "e1") == refused  # type: ignore[arg-type]
    assert await b.type_saved_login(landed, "e1", "example", "password") == refused  # type: ignore[arg-type]
    assert await b.save_new_login(landed, "Example Panel", "https://x.example/join", "s@x.example") == refused  # type: ignore[arg-type]
    assert accounts.list() == []

    assert await b._own_site(on("https://app.example.com/join").deps) == b.OWN_LINK  # type: ignore[arg-type]
    # The place the job was sent to list on stays usable, as does every other site, and an event job anywhere.
    assert await b._own_site(on("https://refercodes.example/add").deps) == ""  # type: ignore[arg-type]
    assert await b._own_site(on("https://example.com/forum", place="https://www.example.com/forum").deps) == ""  # type: ignore[arg-type]
    event = on("https://www.example.com/signup", login_scope="", event_type="comedy")
    assert await b._own_site(event.deps) == ""  # type: ignore[arg-type]


# ── the admin API ───────────────────────────────────────────────────────────


@pytest.fixture
async def client(store, settings):
    ctx = AppContext.build(store, settings.model_copy(update={"task_agent_api_key": SecretStr("k")}))
    transport = httpx.ASGITransport(app=create_app(ctx))
    async with httpx.AsyncClient(transport=transport, base_url="http://agent", headers={"x-api-key": "k"}) as c:
        yield c


async def test_mailbox_api_round_trip(client, monkeypatch):
    empty = (await client.get("/api/affiliate/mailbox")).json()
    assert empty == {
        "mailbox": {"address": "", "imap_host": "", "imap_port": None, "imap_username": "", "has_password": False}
    }
    not_ready = (await client.post("/api/affiliate/mailbox/test")).json()
    assert not_ready["ok"] is False and "first" in not_ready["message"]

    saved = await client.post("/api/affiliate/mailbox", json={**MAILBOX, "password": "s3cret-token"})
    assert saved.status_code == 200 and "s3cret-token" not in saved.text
    assert saved.json() == {"mailbox": {**MAILBOX, "imap_username": "", "has_password": True}}
    assert (await client.get("/api/affiliate/mailbox")).json() == saved.json()
    assert get_secret("affiliate:imap") == "s3cret-token"

    bad = await client.post("/api/affiliate/mailbox", json={**MAILBOX, "address": "nope"})
    assert bad.status_code == 400 and "address" in bad.json()["detail"]
    assert (await client.post("/api/affiliate/mailbox", json={"address": "a@example.com"})).status_code == 422

    logins = []
    monkeypatch.setattr(affiliate, "imap_login", lambda kind, password: logins.append((kind["imap_host"], password)))
    tested = (await client.post("/api/affiliate/mailbox/test")).json()
    assert tested["ok"] is True and "imap.example.com" in tested["message"]
    assert tested["mailbox"]["has_password"] is True and logins == [("imap.example.com", "s3cret-token")]

    def refuse(kind, password):
        raise OSError("no route")

    monkeypatch.setattr(affiliate, "imap_login", refuse)
    failed = (await client.post("/api/affiliate/mailbox/test")).json()
    assert failed["ok"] is False and "Couldn't reach the email server" in failed["message"]
    assert (await client.get("/api/affiliate/mailbox", headers={"x-api-key": "wrong"})).status_code == 401
