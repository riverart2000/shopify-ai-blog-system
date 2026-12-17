"""The `find_mentions` run: requests from digests and Bluesky, replies, the pitch checks and what a finished run
keeps. No real model: the plan checks and the finish hook are called directly."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from mention_config import write_config
from pydantic import SecretStr
from pydantic_ai import ModelRetry

from task_agent import mentions
from task_agent.db import iso, now
from task_agent.mentions import MentionStore, load_config
from task_agent.tasks import TASKS
from task_agent.tasks.base import Finish, JobDeps
from task_agent.tasks.mentions import (
    MentionPlan,
    bluesky_requests,
    check_mention_plan,
    digest_requests,
    mentions_finished,
    reply_mails,
)
from task_agent.tools import web

SE = "http://se.test/api/social-engine"
CATALOGUE = [
    {
        "product_id": "1",
        "title": "Red Light Panel",
        "url": "https://bioluxelab.com/products/panel",
        "type": "Light",
        "tags": [],
        "summary": "A panel",
        "prices": {"GBP": 29.99, "USD": 39.0},
    },
    {
        "product_id": "2",
        "title": "Neck Massager",
        "url": "https://bioluxelab.com/products/neck",
        "type": "Massage",
        "tags": [],
        "summary": "Warm",
        "prices": {"GBP": 49.0},
    },
]
REQUEST = "Writer at Mag wants sleep gadgets for a UK gift guide. Email jo@mag.co.uk by Friday."


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path))
    monkeypatch.setattr(mentions, "load_config", lambda path=None: cfg)
    return cfg


@pytest.fixture
def settings(settings):
    return settings.model_copy(update={"social_api_url": SE, "social_api_key": SecretStr("se-key")})


@pytest.fixture
def notebook(store, config) -> MentionStore:
    return MentionStore(store, config)


@pytest.fixture(autouse=True)
def offline(monkeypatch) -> None:
    async def no_check(url: str) -> None:
        return None

    monkeypatch.setattr(web, "check_public_url", no_check)


@pytest.fixture
def engine():
    """The Social Engine: catalogue, claim check (bans "cure") and backlinks."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{SE}/mentions/catalogue").mock(return_value=httpx.Response(200, json={"products": CATALOGUE}))

        def check(request: httpx.Request) -> httpx.Response:
            text = json.loads(request.content)["text"]
            issues = ["health claim: cure"] if "cure" in text.lower() else []
            return httpx.Response(200, json={"ok": not issues, "issues": issues})

        mock.post(f"{SE}/mentions/check-text").mock(side_effect=check)
        mock.backlinks = []  # type: ignore[attr-defined]

        def backlink(request: httpx.Request) -> httpx.Response:
            mock.backlinks.append(json.loads(request.content))
            return httpx.Response(200, json={"id": f"bl{len(mock.backlinks)}"})

        mock.post(f"{SE}/mentions/backlink").mock(side_effect=backlink)
        yield mock


def queue(store) -> int:
    job_id, _ = store.enqueue("find_mentions", "Find mentions", {"day": "2026-12-17"}, [], created_by="schedule")
    return job_id


def ctx_for(
    store,
    settings,
    job_id: int,
    notebook: MentionStore,
    *,
    request: str = REQUEST,
    pages: dict[str, str] | None = None,
    replies: list[dict] | None = None,
) -> Any:
    deps = JobDeps(job_id, settings, None, store=store)  # type: ignore[arg-type]
    deps.context.update(
        {  # what prepare_mentions hands to the checks
            "catalogue": {p["product_id"]: p for p in CATALOGUE},
            "requests": {"haro:1": {"key": "haro:1", "source": "digest", "text": request}},
            "replies": {r["key"]: r for r in replies or []},
            "pages": pages or {},
        }
    )
    return SimpleNamespace(deps=deps)


def draft(**over: Any) -> dict[str, Any]:
    return {"source": "request", "request_key": "haro:1", "place_name": "Mag", "place_url": "https://mag.co.uk/",
            "contact_email": "jo@mag.co.uk", "answer_url": "", "contact_source_url": "", "market": "GB",
            "product_ids": ["1"], "subject": "Sleep gadgets for your gift guide",
            "body": "Hi Jo, our Red Light Panel is £29.99 and fits your sleep gadgets guide.", "why": "asked",
            **over}  # fmt: skip


def plan(*drafts: dict, replies: list[dict] | None = None) -> MentionPlan:
    return MentionPlan.model_validate({"pitches": list(drafts), "replies": replies or []})


# ── requests ──────────────────────────────────────────────────────────────


async def test_bluesky_keeps_recent_posts_only(config):
    at = datetime(2026, 12, 17, 12, tzinfo=UTC)

    def post(uri: str, days_ago: float, text: str) -> dict:
        return {"uri": uri, "author": {"handle": "writer.bsky.social"},
                "record": {"text": text, "createdAt": (at - timedelta(days=days_ago)).isoformat()}}  # fmt: skip

    posts = [post("at://did:plc:a/app.bsky.feed.post/new1", 1, "#journorequest sleep tips"),
             post("at://did:plc:a/app.bsky.feed.post/old1", 9, "#journorequest old one")]  # fmt: skip
    with respx.mock() as mock:
        mock.get(config.bluesky.search_url).mock(return_value=httpx.Response(200, json={"posts": posts}))
        async with httpx.AsyncClient() as http:
            found = await bluesky_requests(config, http, at)
    assert [r["key"] for r in found] == ["bsky:at://did:plc:a/app.bsky.feed.post/new1"]
    assert found[0]["url"] == "https://bsky.app/profile/writer.bsky.social/post/new1"
    assert found[0]["source"] == "bluesky"


def test_digest_split_and_trimmed(config):
    pieces = [f"{n}) Summary: Request number {n} about wellness " + "x" * 2000 for n in range(1, 41)]
    digest = {"message_id": "<d1@haro>", "from_domain": "helpareporter.com", "text": "\n\n-----\n\n".join(pieces)}
    other = {"message_id": "<o1@x>", "from_domain": "example.com", "text": "1) not a digest"}
    found = digest_requests([digest, other], config)
    assert len(found) == 40
    assert all(len(r["text"]) <= config.max_request_chars for r in found)
    assert found[0]["key"] == "mail:<d1@haro>:1" and found[0]["source"] == "digest"


def test_reply_matched_by_references(store, notebook):
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    reply = {"message_id": "<r1@other.com>", "in_reply_to": "", "references": ["<x@y>", "<p1@bioluxelab.com>"],
             "from_addr": "assistant@other.com", "text": "Thanks"}  # fmt: skip
    found = reply_mails([reply, {**reply, "message_id": "<r2@x>", "references": []}], notebook)
    assert [(r["key"], r["pitch"]["id"]) for r in found] == [("reply:<r1@other.com>", pitch_id)]


def _row() -> dict:
    return {"source": "request", "place_name": "Mag", "place_url": "https://mag.co.uk/", "domain": "mag.co.uk",
            "market": "GB", "products": [], "subject": "Sleep gadgets", "draft": "Hello"}  # fmt: skip


# ── plan checks ───────────────────────────────────────────────────────────


async def test_plan_rejects_unpublished_address(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry, match="ed@mag.co.uk"):
        await check_mention_plan(ctx, plan(draft(contact_email="ed@mag.co.uk")))
    # An address found on a page the run read is fine.
    ctx = ctx_for(store, settings, queue(store), notebook, pages={"https://mag.co.uk/contact": "Pitches: ed@mag.co.uk"})
    ok = await check_mention_plan(
        ctx, plan(draft(contact_email="ed@mag.co.uk", contact_source_url="https://mag.co.uk/contact"))
    )
    assert len(ok.pitches) == 1


@pytest.mark.parametrize(
    ("market", "body", "bad"),
    [
        ("GB", "Our Red Light Panel is £25 and helps sleep.", True),
        ("GB", "Our Red Light Panel is £29.99 and helps sleep.", False),
        ("GB", "Our Red Light Panel is £29.99, now 20% off.", True),
        ("US", "Our Red Light Panel is £29.99 and helps sleep.", True),
        ("US", "Our Red Light Panel is $39 and helps sleep.", False),
        ("GB", "Rated 4.8 stars by buyers.", True),
        ("GB", "See www.bioluxelab.com for more.", True),
    ],
)
async def test_plan_rejects_wrong_price_and_percent(store, settings, notebook, engine, market, body, bad):
    ctx = ctx_for(store, settings, queue(store), notebook)
    if bad:
        with pytest.raises(ModelRetry):
            await check_mention_plan(ctx, plan(draft(market=market, body=body)))
    else:
        assert len((await check_mention_plan(ctx, plan(draft(market=market, body=body)))).pitches) == 1


async def test_plan_rejects_product_with_no_price_in_market(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry, match="USD"):
        await check_mention_plan(ctx, plan(draft(market="US", product_ids=["2"], body="Our Neck Massager is warm.")))


async def test_plan_rejects_claims(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry, match="cure"):
        await check_mention_plan(ctx, plan(draft(body="Our Red Light Panel will cure insomnia.")))


async def test_plan_rejects_blocked_and_recent_domain(store, settings, notebook, engine):
    notebook.block("jo@mag.co.uk", "said no")
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry, match="said no"):
        await check_mention_plan(ctx, plan(draft()))
    store2_notebook = notebook
    with store._connect() as db:
        db.execute("DELETE FROM mention_blocked")
    store2_notebook.add_pitch(1, {**_row(), "domain": "mag.co.uk", "contact_email": "jo@mag.co.uk"})
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry, match="jo@mag.co.uk"):
        await check_mention_plan(ctx, plan(draft()))


async def test_plan_rejects_same_place_twice_and_unoffered_request(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    with pytest.raises(ModelRetry) as raised:
        await check_mention_plan(
            ctx,
            plan(
                draft(),
                draft(),
                draft(
                    request_key="haro:99", place_url="https://b.com/", contact_email="", answer_url="https://b.com/a"
                ),
            ),
        )
    assert "twice" in str(raised.value) and "haro:99" in str(raised.value)


async def test_plan_round_two_drops_bad_pitches(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    bad = draft(
        body="Our Red Light Panel will cure insomnia.",
        place_url="https://other.com/",
        source="guide",
        request_key="",
        contact_email="",
        answer_url="https://other.com/submit",
    )
    with pytest.raises(ModelRetry):
        await check_mention_plan(ctx, plan(draft(), bad))
    kept = await check_mention_plan(ctx, plan(draft(), bad))
    assert [p.place_url for p in kept.pitches] == ["https://mag.co.uk/"]


async def test_plan_caps_pitches_per_day(store, settings, notebook, engine):
    notebook.add_pitch(1, {**_row(), "domain": "a.com"})
    notebook.add_pitch(1, {**_row(), "domain": "b.com"})
    ctx = ctx_for(store, settings, queue(store), notebook)
    second = draft(
        source="guide", request_key="", place_url="https://c.com/", contact_email="", answer_url="https://c.com/submit"
    )
    with pytest.raises(ModelRetry, match="at most 1"):
        await check_mention_plan(ctx, plan(draft(), second))


async def test_plan_needs_exactly_one_way_to_answer(store, settings, notebook, engine):
    with pytest.raises(ValueError):
        plan(draft(answer_url="https://mag.co.uk/answer"))
    with pytest.raises(ValueError):
        plan(draft(contact_email=""))


async def test_plan_rejects_unknown_reply_key(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook)
    note = {"key": "reply:<nope>", "kind": "question", "summary": "?"}
    with pytest.raises(ModelRetry, match="reply:<nope>"):
        await check_mention_plan(ctx, plan(replies=[note]))


# ── finishing ─────────────────────────────────────────────────────────────


async def finish(store, settings, job_id: int, output: MentionPlan | None, status: str = "done") -> None:
    data = output.model_dump(mode="json") if output else None
    if data is not None:
        store.finish(job_id, data)
    await mentions_finished(Finish(store, settings, store.require(job_id), status, output=data))


async def test_finish_stores_pitches_and_follow_ups(store, settings, notebook, engine):
    old = notebook.add_pitch(1, {**_row(), "domain": "old.com", "contact_email": "ed@old.com"})
    notebook.mark_sent(old, "<old@bioluxelab.com>")
    with store._connect() as db:
        db.execute(
            "UPDATE mention_pitches SET sent_at = ?, created_at = ? WHERE id = ?",
            (iso(now() - timedelta(days=8)), iso(now() - timedelta(days=8)), old),
        )
    job_id = queue(store)
    notebook.offer(job_id, ["haro:1"])
    await finish(store, settings, job_id, plan(draft()))
    waiting = notebook.waiting()
    pitch = next(p for p in waiting if p["kind"] == "pitch")
    assert pitch["products"] == [
        {"id": "1", "title": "Red Light Panel", "url": "https://bioluxelab.com/products/panel"}
    ]
    assert pitch["draft"].startswith("Hi Jo") and pitch["contact_email"] == "jo@mag.co.uk"
    nudge = next(p for p in waiting if p["kind"] == "follow_up")
    assert nudge["parent_id"] == old and nudge["draft"] == notebook.config.follow_up_text


async def test_opt_out_words_block_even_if_model_says_question(store, settings, notebook, engine):
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    job_id = queue(store)
    reply = {"key": "reply:<r1@mag>", "pitch": notebook.get(pitch_id),
             "mail": {"from_addr": "jo@mag.co.uk", "text": "Please remove me from your list."}}  # fmt: skip
    output = plan(replies=[{"key": "reply:<r1@mag>", "kind": "question", "summary": "asks"}])
    await finish_with_replies(store, settings, job_id, output, [reply])
    assert notebook.is_blocked("jo@mag.co.uk")
    assert notebook.get(pitch_id)["status"] == "declined"


async def finish_with_replies(store, settings, job_id, output, replies) -> None:
    """Replies are offered with what the finish hook needs (the pitch, the sender, the text), as prepare does."""
    notebook = MentionStore(store, mentions.load_config())
    notebook.offer(job_id, [r["key"] for r in replies], data={r["key"]: reply_data(r) for r in replies})
    await finish(store, settings, job_id, output)


def reply_data(reply: dict) -> dict:
    return {"pitch_id": reply["pitch"]["id"], "from_addr": reply["mail"]["from_addr"], "text": reply["mail"]["text"]}


async def test_auto_reply_keeps_sent(store, settings, notebook, engine):
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    job_id = queue(store)
    reply = {"key": "reply:<r1@mag>", "pitch": notebook.get(pitch_id),
             "mail": {"from_addr": "jo@mag.co.uk", "text": "I'm out of the office until Monday."}}  # fmt: skip
    await finish_with_replies(
        store, settings, job_id, plan(replies=[{"key": reply["key"], "kind": "auto_reply", "summary": "away"}]), [reply]
    )
    assert notebook.get(pitch_id)["status"] == "sent"


async def test_published_reply_goes_live_with_backlink(store, settings, notebook, engine):
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    job_id = queue(store)
    reply = {"key": "reply:<r1@mag>", "pitch": notebook.get(pitch_id),
             "mail": {"from_addr": "jo@mag.co.uk", "text": "It's live!"}}  # fmt: skip
    note = {"key": reply["key"], "kind": "published", "summary": "live", "live_url": "https://mag.co.uk/guide"}
    await finish_with_replies(store, settings, job_id, plan(replies=[note]), [reply])
    row = notebook.get(pitch_id)
    assert row["status"] == "live" and row["live_url"] == "https://mag.co.uk/guide"
    assert engine.backlinks[-1]["status"] == "won" and engine.backlinks[-1]["link_url"] == "https://mag.co.uk/guide"


async def test_failed_run_releases_offered_requests(store, settings, notebook, engine):
    first = queue(store)
    assert notebook.offer(first, ["haro:1", "haro:2"]) == ["haro:1", "haro:2"]
    await finish(store, settings, first, None, status="failed")
    assert notebook.offer(queue(store), ["haro:1", "haro:2"]) == ["haro:1", "haro:2"]


async def test_done_run_keeps_offered_requests(store, settings, notebook, engine):
    first = queue(store)
    notebook.offer(first, ["haro:1"])
    await finish(store, settings, first, plan())
    assert notebook.offer(queue(store), ["haro:1"]) == []


async def test_guide_live_check_saves_backlink(store, settings, notebook, engine):
    pitch_id = notebook.add_pitch(
        1,
        {
            **_row(),
            "source": "guide",
            "place_url": "https://guide.com/best-gifts",
            "domain": "guide.com",
            "answer_url": "https://guide.com/submit",
        },
    )
    notebook.mark_sent(pitch_id, "")
    engine.get("https://guide.com/best-gifts").mock(
        return_value=httpx.Response(200, html='<a href="https://bioluxelab.com/products/x">Panel</a>')
    )
    await finish(store, settings, queue(store), plan())
    assert notebook.get(pitch_id)["status"] == "live"
    assert engine.backlinks[-1]["status"] == "won"
    assert engine.backlinks[-1]["link_url"] == "https://guide.com/best-gifts"


def test_find_mentions_is_registered_but_not_a_template_type():
    from task_agent.tasks import TEMPLATE_TYPES

    assert "find_mentions" in TASKS and "find_mentions" not in TEMPLATE_TYPES


# ── review fixes ──────────────────────────────────────────────────────────


def _bsky(n: int, email: str) -> dict:
    return {"key": f"bsky:{n}", "source": "bluesky", "url": f"https://bsky.app/profile/w{n}/post/{n}",
            "text": f"#journorequest sleep gadgets wanted, email {email}"}  # fmt: skip


async def test_requests_from_one_service_are_keyed_on_the_recipient(store, settings, notebook, engine):
    """Two Bluesky requests (both on bsky.app) to different writers are both fine; bsky.app is not 'a place'."""
    notebook.add_pitch(1, {**_row(), "place_url": "https://bsky.app/profile/x/post/0", "domain": "bsky.app",
                           "contact_email": "old@writer.com"})  # fmt: skip
    ctx = ctx_for(store, settings, queue(store), notebook)
    ctx.deps.context["requests"].update({"bsky:1": _bsky(1, "a@one.com"), "bsky:2": _bsky(2, "b@two.com")})
    two = [draft(request_key=f"bsky:{n}", place_url=f"https://bsky.app/profile/w{n}/post/{n}", contact_email=e,
                 place_name=f"Writer {n}") for n, e in ((1, "a@one.com"), (2, "b@two.com"))]  # fmt: skip
    kept = await check_mention_plan(ctx, plan(*two))
    assert [p.contact_email for p in kept.pitches] == ["a@one.com", "b@two.com"]


async def test_contact_must_match_a_whole_address(store, settings, notebook, engine):
    ctx = ctx_for(store, settings, queue(store), notebook, request="Pitch ajo@mag.co.uk by Friday.")
    with pytest.raises(ModelRetry, match="jo@mag.co.uk isn't in the request"):
        await check_mention_plan(ctx, plan(draft()))


async def test_every_offered_reply_needs_a_note(store, settings, notebook, engine):
    reply = {"key": "reply:<r1@mag>", "pitch_id": 1}
    ctx = ctx_for(store, settings, queue(store), notebook, replies=[reply])
    with pytest.raises(ModelRetry, match="reply:<r1@mag>"):
        await check_mention_plan(ctx, plan())


async def test_reply_without_a_note_still_reaches_joe(store, settings, notebook, engine):
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    reply = {"key": "reply:<r1@mag>", "pitch": notebook.get(pitch_id),
             "mail": {"from_addr": "jo@mag.co.uk", "text": "Yes please, send details."}}  # fmt: skip
    await finish_with_replies(store, settings, queue(store), plan(), [reply])
    row = notebook.get(pitch_id)
    assert row["status"] == "replied" and "info@" in row["reply_summary"]


async def test_reply_skips_waiting_follow_up(store, settings, notebook, engine):
    """A follow-up card made before the answer came in must not go out afterwards."""
    pitch_id = notebook.add_pitch(1, {**_row(), "contact_email": "jo@mag.co.uk"})
    notebook.mark_sent(pitch_id, "<p1@bioluxelab.com>")
    nudge = notebook.add_follow_up(notebook.get(pitch_id))
    reply = {"key": "reply:<r1@mag>", "pitch": notebook.get(pitch_id),
             "mail": {"from_addr": "jo@mag.co.uk", "text": "Please remove me."}}  # fmt: skip
    note = {"key": reply["key"], "kind": "declined", "summary": "no"}
    await finish_with_replies(store, settings, queue(store), plan(replies=[note]), [reply])
    assert notebook.get(nudge)["status"] == "skipped"


async def test_resumed_run_rebuilds_its_context(store, settings, notebook, engine):
    """After a restart the worker resumes from the checkpoint without running prepare: the checks still work."""
    job_id = queue(store)
    notebook.offer(job_id, ["haro:1"], data={"haro:1": {"key": "haro:1", "source": "digest", "text": REQUEST}})
    deps = JobDeps(job_id, settings, None, store=store)  # type: ignore[arg-type]
    kept = await check_mention_plan(SimpleNamespace(deps=deps), plan(draft()))
    assert len(kept.pitches) == 1


async def test_retry_later_keeps_offered_requests(store, settings, notebook, engine):
    first = queue(store)
    notebook.offer(first, ["haro:1"])
    await finish(store, settings, first, None, status="queued")
    assert notebook.offer(queue(store), ["haro:1"]) == []


async def test_guide_check_refuses_a_redirect_to_the_local_network(store, settings, notebook, engine, monkeypatch):
    async def public_only(url: str) -> None:
        if "127.0.0.1" in url:
            raise web.BlockedURL("local network")

    monkeypatch.setattr(web, "check_public_url", public_only)
    pitch_id = notebook.add_pitch(1, {**_row(), "source": "guide", "place_url": "https://guide.com/best",
                                      "domain": "guide.com", "answer_url": "https://guide.com/submit"})  # fmt: skip
    notebook.mark_sent(pitch_id, "")
    engine.get("https://guide.com/best").mock(
        return_value=httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
    )
    engine.get("http://127.0.0.1/admin").mock(return_value=httpx.Response(200, html="bioluxelab.com"))
    await finish(store, settings, queue(store), plan())
    assert notebook.get(pitch_id)["status"] == "sent"
    assert not engine.routes[-1].called
