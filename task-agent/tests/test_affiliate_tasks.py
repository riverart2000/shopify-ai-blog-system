"""Affiliate links: the template, a run's plan and its checks, what code does with the plan, the outside-place job,
the schedule, the admin API and Telegram. No real model, browser, mailbox, Telegram or internet: the Social Engine
and every web page are stubbed, and nothing is published."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from pydantic import SecretStr
from pydantic_ai import ModelRetry

from task_agent import affiliate
from task_agent.accounts import AFFILIATE_SCOPE
from task_agent.affiliate import AffiliateConfig, AffiliateStore
from task_agent.api import AppContext, create_app
from task_agent.db import iso, now
from task_agent.promotion import PromotionStore, target_skip
from task_agent.tasks import TASKS
from task_agent.tasks.affiliate import (
    SCHEDULE,
    LinkPayload,
    LinkPlan,
    PlannedPost,
    check_link_plan,
    figures,
    final_text,
    link_finished,
    link_place_finished,
    link_starting,
    refresh_numbers,
    sync_listings,
    template_choices,
)
from task_agent.tasks.base import Finish, JobDeps
from task_agent.telegram.bot import TelegramBot
from task_agent.templates import TemplateStore
from task_agent.tools import browser as b
from task_agent.tools import web
from task_agent.worker import Worker

SE = "http://social.test/api/social-engine"
LINK = "https://example.com/r/abc?x=1&y=2"
OFFER = "Join Example Panel. New members get a $50 bonus after their first paid study."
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
    "ad_labels": {"default": "#ad", "linkedin": "#sponsored"},
    "ad_label_position": "start",
    "excluded_providers": ["reddit"],
    "unticked_providers": ["instagram"],
    "planner": {"max_steps": 60, "max_minutes": 45},
    "poster": {"max_steps": 150, "max_minutes": 60},
    "engine_timeout_seconds": 240,
    "post_numbers": ["views", "likes", "comments"],
    "signup_name": "Sam Example",
    "inbox_minutes": 30,
    "inbox_messages": 10,
}
CHANNELS = [
    {"channel_id": "li", "provider": "linkedin", "name": "Sam Example", "enabled": True, "disabled": False,
     "max_length": 3000, "supports_comments": True, "media_required": False},
    {"channel_id": "th", "provider": "threads", "name": "sam", "enabled": True, "disabled": False,
     "max_length": 120, "supports_comments": False, "media_required": False},
    {"channel_id": "ig", "provider": "instagram", "name": "sam.pics", "enabled": True, "disabled": False,
     "max_length": 2200, "supports_comments": True, "media_required": True},
    {"channel_id": "rd", "provider": "reddit", "name": "u/sam", "enabled": True, "disabled": False,
     "max_length": 10000, "supports_comments": True, "media_required": False},
    {"channel_id": "off", "provider": "tumblr", "name": "old blog", "enabled": False, "disabled": False,
     "max_length": 4000, "supports_comments": False, "media_required": False},
]  # fmt: skip
BRIEF = {
    "programme": "Example Panel", "offer": "Paid research studies", "who_qualifies": "Adults in the UK",
    "new_person_gets": "$50 after a first paid study", "joe_gets": "$50 per person", "bans": "No spam",
    "public_sharing_allowed": True, "dashboard_url": "", "terms_url": "",
}  # fmt: skip


@pytest.fixture(autouse=True)
def config(monkeypatch) -> AffiliateConfig:
    """Example settings instead of config/affiliate.json."""
    cfg = AffiliateConfig.model_validate(EXAMPLE)
    monkeypatch.setattr(affiliate, "load_config", lambda path=None: cfg)
    return cfg


@pytest.fixture(autouse=True)
def offline(monkeypatch) -> None:
    async def no_check(url: str) -> None:
        return None

    monkeypatch.setattr(web, "check_public_url", no_check)


@pytest.fixture
def settings(settings):
    return settings.model_copy(update={"social_api_url": SE, "social_api_key": SecretStr("se-key")})


@pytest.fixture
def links(store, config, settings) -> AffiliateStore:
    return AffiliateStore(store, config, ZoneInfo(settings.store_timezone))


@pytest.fixture
def engine():
    """The Social Engine: the brand's profiles, and a ready-post route that schedules whatever it is sent."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{SE}/channels").mock(return_value=httpx.Response(200, json={"channels": CHANNELS}))
        mock.sent = []  # type: ignore[attr-defined]

        def schedule(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            mock.sent.append(body)
            when = int(datetime.fromisoformat(body["day"] + "T12:00:00+00:00").timestamp())
            return httpx.Response(
                200, json={"ok": True, "post_id": f"p{len(mock.sent)}", "scheduled_at": when, "picture": False,
                           "warnings": []},
            )  # fmt: skip

        mock.ready = mock.post(f"{SE}/ready-posts").mock(side_effect=schedule)  # type: ignore[attr-defined]
        yield mock


def today(links: AffiliateStore):
    return datetime.now(links.tz).date()


def queue_link(store, *, profiles: str = "li,th", created_by: str = "admin", my_experience: str = "") -> int:
    templates = TemplateStore(store)
    values = {"link": LINK, "about": "Paid studies", "my_experience": my_experience, "profiles": profiles}
    title, payload = templates.build_job(templates.get("promote-affiliate-link"), values)
    job_id, _ = store.enqueue("promote_link", title, payload, [], created_by=created_by)
    return job_id


async def started(store, settings, links, **queue: Any) -> tuple[int, dict[str, Any]]:
    """A run whose start hook has saved the link and its offer page."""
    job_id = queue_link(store, **queue)
    with respx.mock(assert_all_called=False) as pages:
        pages.get(LINK).mock(return_value=httpx.Response(200, html=f"<title>Example Panel</title><p>{OFFER}</p>"))
        assert await link_starting(store, store.require(job_id), None, settings) is None
    return job_id, links.find_link(LINK)


def post(channel: str = "li", text: str = "Paid studies pay real money for your opinion.", **over: Any) -> dict:
    return {"channel_id": channel, "angle": "side income", "format": "short story", "tone": "plain", "text": text,
            "link_in": "post", "image_prompt": "", **over}  # fmt: skip


def plan(*posts: dict, **over: Any) -> dict[str, Any]:
    base = {"brief": BRIEF, "posts": list(posts), "learned": "Directories list it", "ideas": "A how-to thread",
            "next_steps": "Try a question format"}  # fmt: skip
    return LinkPlan.model_validate({**base, **over}).model_dump(mode="json")


def ctx_for(store, settings, job_id: int, seen: tuple[str, ...] = ()) -> Any:
    payload = LinkPayload.model_validate(store.require(job_id).payload)
    deps = JobDeps(job_id, settings, None, store=store, payload=payload, seen_domains=set(seen))  # type: ignore[arg-type]
    return SimpleNamespace(deps=deps)


async def finish(store, settings, job_id: int, output: dict | None, status: str = "done") -> None:
    if output is not None:
        store.finish(job_id, output)
    await link_finished(Finish(store, settings, store.require(job_id), status, output=output))


# ── the template ────────────────────────────────────────────────────────────


async def test_template_builds_payload_with_ticks(store, settings, engine):
    templates = TemplateStore(store)
    template = templates.get("promote-affiliate-link")
    fields = {f["name"]: f for f in template.to_dict(None, await template_choices(settings))["fields"]}
    assert [o["value"] for o in fields["how_often"]["options"]] == list(EXAMPLE["frequencies"])
    assert fields["how_often"]["default"] == "every day" and "multiple" not in fields["how_often"]
    # Reddit is never offered, a switched-off profile isn't either, and Instagram starts unticked.
    assert fields["profiles"]["options"] == [
        {"value": "li", "label": "Linkedin: Sam Example"},
        {"value": "th", "label": "Threads: sam"},
        {"value": "ig", "label": "Instagram: sam.pics"},
    ]
    assert fields["profiles"]["multiple"] is True and fields["profiles"]["default"] == "li,th"
    assert fields["link"]["required"] and not fields["about"]["required"] and fields["about"]["multiline"]

    title, payload = templates.build_job(template, {"link": LINK, "profiles": "li,th", "how_often": "every week"})
    assert payload["profiles"] == ["li", "th"] and payload["how_often"] == "every week"
    assert payload["link"] == LINK and LINK in payload["brief"] and title.startswith("Promote an affiliate link")
    assert LinkPayload.model_validate(payload).login_scope == AFFILIATE_SCOPE
    _, unticked = templates.build_job(template, {"link": LINK, "profiles": ""})  # nothing ticked means no profiles
    assert unticked["profiles"] == [] and unticked["how_often"] == "every day"
    for bad in ({"link": "http://example.com/r/abc"}, {"link": LINK, "how_often": "hourly"}):
        with pytest.raises(ValueError, match="can't be queued"):
            templates.build_job(template, bad)
    assert TASKS["promote_link"].summary and TASKS["promote_link_post"].summary


async def test_how_often_left_empty_takes_the_settings_files_default(store, settings, engine, monkeypatch):
    cfg = AffiliateConfig.model_validate({**EXAMPLE, "default_frequency": "every other day"})
    monkeypatch.setattr(affiliate, "load_config", lambda path=None: cfg)
    templates = TemplateStore(store)
    template = templates.get("promote-affiliate-link")
    fields = {f["name"]: f for f in template.to_dict(None, await template_choices(settings))["fields"]}
    assert fields["how_often"]["default"] == "every other day"  # what the New task form starts on
    _, payload = templates.build_job(template, {"link": LINK, "profiles": ""})
    assert payload["how_often"] == "every other day"
    assert LinkPayload.model_validate({"brief": "Promote it", "link": LINK}).how_often == "every other day"


async def test_template_queues_when_engine_is_down(store, settings):
    with respx.mock() as mock:
        mock.get(f"{SE}/channels").mock(side_effect=httpx.ConnectError("down"))
        choices = await template_choices(settings)
    assert choices["profiles"] == {"options": [], "multiple": True, "default": ""}
    assert choices["how_often"]["options"]
    assert store.require(queue_link(store, profiles="")).payload["profiles"] == []


async def test_link_without_profiles(store, settings, links, engine):
    job_id, link = await started(store, settings, links, profiles="")
    assert link["profiles"] == [] and link["status"] == "active" and "$50 bonus" in link["offer_text"]
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(plan()))
    with pytest.raises(ModelRetry, match="isn't free today"):  # the brand has that profile, the link doesn't
        await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(plan(post("li"))))
    await finish(store, settings, job_id, plan())
    link = links.get_link(link["id"])
    assert link["last_run"] and link["brief"]["programme"] == "Example Panel" and not engine.sent
    assert [n["kind"] for n in links.notes(link["id"])] == ["learned", "ideas", "next"]


# ── the text that goes out ──────────────────────────────────────────────────


def test_final_text_adds_link_and_label_once():
    def made(text: str, link_in: str, position: str) -> tuple[str, str]:
        return final_text(PlannedPost.model_validate(post(text=text, link_in=link_in)), LINK, "#ad", position)

    assert made("Worth a look.", "post", "start") == (f"#ad Worth a look.\n{LINK}", "")
    assert made("Worth a look.", "post", "end") == (f"Worth a look. #ad\n{LINK}", "")
    assert made("Worth a look.", "first_comment", "start") == ("#ad Worth a look.", LINK)
    assert made("Worth a look.", "first_comment", "end") == ("Worth a look. #ad", LINK)
    # The model wrote them anyway: its label comes out and code's goes in, and the link is left exactly as it is.
    assert made(f"Worth a look #AD\n{LINK}", "post", "start") == (f"#ad Worth a look\n{LINK}", "")
    assert made(f"See {LINK} today", "first_comment", "end") == (f"See {LINK} today #ad", "")
    assert made("Good #advice here.", "post", "start")[0].startswith("#ad Good #advice")  # "#advice" is no label
    assert made("#ad", "first_comment", "end") == ("#ad", LINK)


@pytest.mark.parametrize("position", ["start", "end"])
@pytest.mark.parametrize(
    "written", ["#ad-free surveys that pay", "No #ad here", "see #ad.", "great #AD", "#advert", "Plain words"]
)
def test_final_text_never_trusts_a_label_in_the_text(written: str, position: str):
    """Text that merely contains the label is not labelled: code's own label is always there, once, in its place."""
    text, _ = final_text(PlannedPost.model_validate(post(text=written, link_in="first_comment")), LINK, "#ad", position)
    assert text.startswith("#ad ") if position == "start" else text.endswith(" #ad")
    rest = text[4:] if position == "start" else text[:-4]
    assert "#ad" not in rest.replace("#ad-free", "").replace("#advert", "").lower()  # the model's own label is gone
    assert ("#ad-free" in written) == ("#ad-free" in rest) and ("#advert" in written) == ("#advert" in rest)


# ── the plan's checks ───────────────────────────────────────────────────────


async def refused(store, settings, job_id: int, output: dict, match: str, seen: tuple[str, ...] = ()) -> None:
    with pytest.raises(ModelRetry, match=match):
        await check_link_plan(ctx_for(store, settings, job_id, seen), LinkPlan.model_validate(output))


async def test_plan_rejects_channel_that_is_not_free(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(plan(post("li"))))
    await refused(store, settings, job_id, plan(post("ig")), "isn't free today")  # not ticked for this link
    await refused(store, settings, job_id, plan(post("li"), post("li", text="Another one.")), "more than once")
    await refused(store, settings, job_id, plan(post("li"), brief=None), "brief")  # first run: the brief is a must
    other = links.upsert_link("https://example.org/r/zzz", how_often="every day", profiles=["li"])
    links.add_action(other["id"], None, kind="post", channel_id="li", scheduled_for=today(links), status="scheduled")
    await refused(store, settings, job_id, plan(post("li")), "isn't free today")  # another link's ad is on it today
    engine.get(f"{SE}/channels").mock(side_effect=httpx.ConnectError("down"))
    await refused(store, settings, job_id, plan(post("th")), "isn't free today")  # no engine: nothing is known free


async def test_plan_rejects_unknown_money_figure(store, settings, links, engine):
    job_id, _ = await started(store, settings, links)
    await refused(store, settings, job_id, plan(post(text="Earn $500 a month from home.")), r"\$500")
    await refused(store, settings, job_id, plan(post(text="You keep 20% of every study.")), "20%")
    await refused(store, settings, job_id, plan(post(text="A £50 bonus is waiting.")), "£50")  # dollars, not pounds
    ok = plan(post(text="New members get a 50 dollar bonus after a first paid study."))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(ok))
    await refused(store, settings, job_id, plan(post(text="More at https://bit.ly/x")), "web address")


MADE_UP = (
    "Earn 100$ per study", "A 50€ bonus", "Get 70 bucks", "Earn five hundred pounds a month", "Worth ¥5000",
    "It can 2x your money", "People make £1 million a year", "A £2m prize pool", "Earn 5k a month", "70 $ extra",
    "Twenty-five dollars each", "Fifty per cent back", "Earn 50p a survey", "USD 70 each", "Hundreds of pounds",
)  # fmt: skip


@pytest.mark.parametrize("claim", MADE_UP)
@pytest.mark.parametrize("field", ["text", "image_prompt"])
async def test_plan_rejects_made_up_figure_however_written(store, settings, links, engine, claim: str, field: str):
    job_id, _ = await started(store, settings, links)
    await refused(store, settings, job_id, plan(post(**{field: claim})), "not on the offer page")


def test_figures_reads_scale_and_side_of_the_sign():
    assert set(figures("£1 million, £2m, $5K, 3 million dollars and £1")) == {
        ("£", Decimal(1_000_000)), ("£", Decimal(2_000_000)), ("$", Decimal(5_000)), ("$", Decimal(3_000_000)),
        ("£", Decimal(1)),
    }  # fmt: skip
    assert set(figures("100$ or 50 €, 50 bucks, ¥5000, ₹500, 100 % back")) == {
        ("$", Decimal(100)), ("€", Decimal(50)), ("$", Decimal(50)), ("¥", Decimal(5000)), ("₹", Decimal(500)),
        ("%", Decimal(100)),
    }  # fmt: skip
    assert set(figures("2x your money, 5k a month")) == {("x", Decimal(2)), ("", Decimal(5000))}
    assert set(figures("50p, 99 cents, GBP 20, usd5")) == {
        ("pence", Decimal(50)), ("cents", Decimal(99)), ("£", Decimal(20)), ("$", Decimal(5)),
    }  # fmt: skip
    assert set(figures("from 5, $10 each, or 100 $5 vouchers")) == {("$", Decimal(10)), ("$", Decimal(5))}
    # Words can't be worked out, so they only ever match the same words in the sources.
    assert set(figures("Five hundred  pounds")) == {("words", "five hundred pounds")}
    assert figures("someone pounds the table, often dollars matter, a 5 minute job, 1080 x 1920, £5 back") == {
        ("£", Decimal(5)): "£5"
    }


async def test_plan_accepts_figures_the_sources_state(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    links._update_link(link["id"], about="Top earners make £1 million. A 50 € bonus, or 2x points in week one.")
    fine = plan(post(text="50€ to start, and 2 x points. Top earners: £1m.", image_prompt="Text: 50 dollars"))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(fine))
    await refused(store, settings, job_id, plan(post(text="Top earners make £1.")), "£1")  # £1 is not £1 million


async def test_plan_accepts_figure_from_terms_page(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    terms = "https://example.com/referral-terms"
    output = plan(post(text="Refer a friend and you both get 15% extra."), brief={**BRIEF, "terms_url": terms})
    page = engine.get(terms).mock(return_value=httpx.Response(200, html="<p>Both sides receive 15% extra.</p>"))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(output))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(output))
    assert page.call_count == 1  # read once, then kept with the offer text
    assert "15% extra" in links.get_link(link["id"])["offer_text"]


async def test_plan_rejects_first_person_earnings_without_experience(store, settings, links, engine):
    job_id, _ = await started(store, settings, links)
    await refused(store, settings, job_id, plan(post(text="I earned a nice bonus doing studies.")), "My experience")
    await refused(store, settings, job_id, plan(post(text="I've been paid twice already.")), "My experience")
    fine = plan(post(text="I made an account in two minutes."))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(fine))


EARNINGS_CLAIMS = (
    "Made $50 in my first week.", "Got paid $50 last week!", "My first payout was $50", "They paid me $50",
    "I received $50", "Just cashed out $50", "$50 landed in my account yesterday", "I pocketed $50",
    "I'm making money with this", "Signed up, did one study and got paid $50.", "💸 Earned $50 already",
    "Me: $50 richer after one study", "They sent me $50 the same day",
)  # fmt: skip
NO_CLAIM = (
    "Get paid $50 for your first study.", "You can earn $50 after a first paid study.", "Made for busy people.",
    "Members get paid $50 after a first study.", "Use my link and you get a $50 bonus.", "I received an email.",
    "My first study took ten minutes.", "They sent me a code by email.",
)  # fmt: skip


@pytest.mark.parametrize("claim", EARNINGS_CLAIMS)
@pytest.mark.parametrize("field", ["text", "image_prompt"])
async def test_plan_rejects_earnings_claim_in_any_form(store, settings, links, engine, claim: str, field: str):
    """$50 is on the offer page, so only the claim that Joe himself was paid can stop these."""
    job_id, _ = await started(store, settings, links)
    await refused(store, settings, job_id, plan(post(**{field: claim})), "My experience")


@pytest.mark.parametrize("text", NO_CLAIM)
async def test_plan_accepts_text_with_no_claim_of_joes_own(store, settings, links, engine, text: str):
    job_id, _ = await started(store, settings, links)
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(plan(post(text=text))))


async def test_first_person_earnings_allowed_with_experience(store, settings, links, engine):
    job_id, _ = await started(store, settings, links, my_experience="I got paid $50 for my first study.")
    mine = plan(post(text="I got paid $50 for my first study."))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(mine))


async def test_plan_rejects_reused_text(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    used = f"#sponsored Paid studies pay real money for your opinion.\n{LINK}"
    links.add_action(link["id"], None, kind="post", channel_id="li", status="published", text=used,
                     scheduled_for=today(links) - timedelta(days=3))  # fmt: skip
    await refused(store, settings, job_id, plan(post("li")), "already used")
    await refused(store, settings, job_id, plan(post("li", text="Same words."), post("th", text="Same words.")), "same")


async def test_plan_rejects_text_over_limit_after_label_and_link(store, settings, links, engine):
    job_id, _ = await started(store, settings, links)
    fits_alone = "x" * 100  # Threads allows 120 here: fine alone, too long with "#ad " and the link's line
    await refused(store, settings, job_id, plan(post("th", text=fits_alone)), "too long")
    await refused(store, settings, job_id, plan(post("th", text="Short.", link_in="first_comment")), "first comment")
    short = plan(post("th", text="Short and plain."))
    await check_link_plan(ctx_for(store, settings, job_id), LinkPlan.model_validate(short))
    # Counted on the text that goes out: these 85 characters and the link's line fit 120 only without code's label.
    await refused(store, settings, job_id, plan(post("th", text="#ad-free " + "x" * 76)), "too long")


async def test_plan_rejects_place_never_seen_or_on_the_links_own_site(store, settings, links, engine):
    job_id, _ = await started(store, settings, links)
    place = {"name": "Refer Codes", "url": "https://refercodes.example/add", "rules": "Referral links welcome"}
    await refused(store, settings, job_id, plan(place=place), "never came up")
    seen = ctx_for(store, settings, job_id, ("refercodes.example",))
    await check_link_plan(seen, LinkPlan.model_validate(plan(place=place)))
    own = {**place, "url": "https://example.com/community"}
    await refused(store, settings, job_id, plan(place=own), "own site", ("example.com",))


# ── what code does with the plan ────────────────────────────────────────────


async def test_finish_sends_posts_and_records_actions(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    output = plan(post("li", link_in="first_comment", image_prompt="A desk with a laptop"), post("th", text="Short."),
                  referrals=4, paid_referrals=1)  # fmt: skip
    await finish(store, settings, job_id, output)
    li, th = engine.sent
    assert li == {
        "store_id": "example-brand", "channel_id": "li", "day": today(links).isoformat(),
        "text": "#sponsored Paid studies pay real money for your opinion.", "first_comment": LINK,
        "image_prompt": "A desk with a laptop", "dedupe_key": f"affiliate:{job_id}:li",
    }  # fmt: skip
    assert th["text"] == f"#ad Short.\n{LINK}" and th["first_comment"] == ""  # the link, query string and all
    actions = links.actions(link["id"])
    assert [(a["channel_id"], a["status"], a["post_id"], a["scheduled_for"]) for a in actions] == [
        ("li", "scheduled", "p1", today(links).isoformat()),
        ("th", "scheduled", "p2", today(links).isoformat()),
    ]
    assert actions[0]["text"] == li["text"] and actions[0]["angle"] == "side income" and actions[0]["job_id"] == job_id
    link = links.get_link(link["id"])
    assert link["programme"] == "Example Panel" and link["referrals"] == 4 and link["paid_referrals"] == 1
    assert link["last_run"] and link["next_run"] > iso(now())
    assert links.free_profiles(link, today(links)) == []


async def test_finish_twice_posts_once(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    output = plan(post("li"))
    await finish(store, settings, job_id, output)
    await link_finished(Finish(store, settings, store.require(job_id), "done", output=output))
    assert engine.ready.call_count == 1 and len(links.actions(link["id"])) == 1
    assert len(links.notes(link["id"])) == 3


async def test_engine_down_drops_posts_and_reschedules(store, settings, links):
    job_id, link = await started(store, settings, links)
    with respx.mock() as down:
        down.route(url__startswith=SE).mock(side_effect=httpx.ConnectError("down"))
        await finish(store, settings, job_id, plan(post("li"), post("th", text="Short.")))
    actions = links.actions(link["id"])
    assert [a["status"] for a in actions] == ["dropped", "dropped"]
    assert all("Social Engine" in a["note"] for a in actions)
    link = links.get_link(link["id"])
    assert link["last_run"] is None  # the run didn't count, so the link is first in line tomorrow
    tomorrow = datetime.fromisoformat(link["next_run"]).astimezone(links.tz)
    assert tomorrow.date() == today(links) + timedelta(days=1) and tomorrow.hour == EXAMPLE["run_hour"]
    assert links.free_profiles(link, today(links)) == ["li", "th"]  # a dropped post doesn't use up the day
    assert links.notes(link["id"], "learned")  # what it learned is kept all the same


async def test_no_profile_free_means_the_run_goes_again_tomorrow(store, settings, links, engine):
    """Another link's ad took the only profile today: a weekly link must not wait a whole week for its turn."""
    job_id, link = await started(store, settings, links, profiles="li")
    links.set_how_often(link["id"], "every week")
    other = links.upsert_link("https://example.org/r/zzz", how_often="every day", profiles=["li"])
    links.add_action(other["id"], None, kind="post", channel_id="li", scheduled_for=today(links), status="scheduled")
    await finish(store, settings, job_id, plan())  # no profile was free, so no post could be planned
    link = links.get_link(link["id"])
    assert link["last_run"] is None and not engine.sent
    assert datetime.fromisoformat(link["next_run"]).astimezone(links.tz).date() == today(links) + timedelta(days=1)
    assert links.notes(link["id"], "learned")


async def test_engine_without_key_drops_posts(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await finish(store, settings.model_copy(update={"social_api_key": SecretStr("")}), job_id, plan(post("li")))
    (action,) = links.actions(link["id"])
    assert action["status"] == "dropped" and "key isn't set" in action["note"] and not engine.sent


async def test_engine_down_with_no_posts_planned_still_reschedules(store, settings, links):
    """With the engine down the planner is told no profile is free, so it plans none: the run still doesn't count."""
    job_id, link = await started(store, settings, links)
    with respx.mock() as down:
        down.route(url__startswith=SE).mock(side_effect=httpx.ConnectError("down"))
        await finish(store, settings, job_id, plan())
    link = links.get_link(link["id"])
    assert link["last_run"] is None
    assert datetime.fromisoformat(link["next_run"]).astimezone(links.tz).date() == today(links) + timedelta(days=1)


async def test_no_answer_from_the_engine_keeps_the_post_counted(store, settings, links, engine):
    """A timeout is not "never went out": the engine may still publish, so the profile stays taken that day."""
    job_id, link = await started(store, settings, links)
    engine.ready.mock(side_effect=httpx.ReadTimeout("slow"))
    await finish(store, settings, job_id, plan(post("li")))
    (action,) = links.actions(link["id"])
    assert action["status"] == "scheduled" and "isn't known" in action["note"]
    asked = [json.loads(call.request.content)["dedupe_key"] for call in engine.ready.calls]
    assert asked == [f"affiliate:{job_id}:li"] * 2  # asked once more, with the same key
    assert links.free_profiles(links.get_link(link["id"]), today(links)) == ["th"]
    await refresh_numbers(settings, links, link["id"])  # a later run doesn't free the day either
    (action,) = links.actions(link["id"])
    assert action["status"] == "scheduled" and "isn't known" in action["note"]


async def test_engine_error_then_an_answer_on_the_second_ask(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    answers = iter([httpx.Response(502, text="Bad gateway"), httpx.Response(200, json={"ok": True, "post_id": "p7"})])
    engine.ready.mock(side_effect=lambda request: next(answers))
    await finish(store, settings, job_id, plan(post("li")))
    (action,) = links.actions(link["id"])
    assert (action["status"], action["post_id"], action["note"]) == ("scheduled", "p7", "")
    assert links.get_link(link["id"])["last_run"]


async def test_only_a_refusal_from_the_engine_drops_the_post(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    engine.ready.mock(return_value=httpx.Response(422, json={"detail": "Sam takes videos only."}))
    await finish(store, settings, job_id, plan(post("li")))
    (action,) = links.actions(link["id"])
    assert action["status"] == "dropped" and "videos only" in action["note"] and engine.ready.call_count == 1
    assert links.free_profiles(links.get_link(link["id"]), today(links)) == ["li", "th"]


async def test_post_with_no_answer_recorded_stays_counted(store, settings, links, engine):
    """The worker stopped between recording a post and the engine's answer: the engine may have it, so it counts."""
    _, link = await started(store, settings, links)
    lost = links.add_action(
        link["id"], 1, kind="post", channel_id="li", text="x", scheduled_for=today(links), status="scheduled"
    )
    await refresh_numbers(settings, links, link["id"])
    (action,) = links.actions(link["id"])
    assert action["id"] == lost and action["status"] == "scheduled" and "isn't known" in action["note"]
    assert links.free_profiles(links.get_link(link["id"]), today(links)) == ["th"]


async def test_refresh_keeps_a_failed_post_counted_and_follows_the_engines_day(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await finish(store, settings, job_id, plan(post("li")))
    day, tomorrow = today(links), today(links) + timedelta(days=1)

    def engine_says(status: str, on: date) -> None:
        when = int(datetime.combine(on, time(12), links.tz).timestamp())
        target = {"channel_id": "li", "scheduled_at": when}
        engine.get(f"{SE}/posts/p1").mock(
            return_value=httpx.Response(200, json={"post": {"status": status, "scheduled_at": 0, "targets": [target]}})
        )

    engine_says("failed", day)  # the engine may try it again today, so the profile stays taken
    await refresh_numbers(settings, links, link["id"])
    (action,) = links.actions(link["id"])
    assert (action["status"], action["scheduled_for"]) == ("failed", day.isoformat())
    assert links.free_profiles(link, day) == ["th"]

    engine_says("failed", tomorrow)  # the engine moved its next try: the agent's day moves with it
    await refresh_numbers(settings, links, link["id"])
    assert links.actions(link["id"])[0]["scheduled_for"] == tomorrow.isoformat()
    assert links.free_profiles(link, day) == ["li", "th"] and links.free_profiles(link, tomorrow) == ["th"]

    engine_says("published", tomorrow)
    await refresh_numbers(settings, links, link["id"])
    assert links.actions(link["id"])[0]["status"] == "published"


async def test_no_time_today_moves_to_tomorrow(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    day, tomorrow = today(links), today(links) + timedelta(days=1)

    def no_room_today(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        engine.sent.append(body)
        if body["day"] == day.isoformat() or body["channel_id"] == "th":
            return httpx.Response(200, json={"ok": False, "reason": "no_time", "message": "No time left that day."})
        when = int(datetime.fromisoformat(body["day"] + "T12:00:00+00:00").timestamp())
        return httpx.Response(200, json={"ok": True, "post_id": "p9", "scheduled_at": when})

    engine.ready.mock(side_effect=no_room_today)
    await finish(store, settings, job_id, plan(post("li"), post("th", text="Short.")))
    assert [(s["channel_id"], s["day"]) for s in engine.sent] == [
        ("li", day.isoformat()), ("li", tomorrow.isoformat()), ("th", day.isoformat()), ("th", tomorrow.isoformat()),
    ]  # fmt: skip
    assert len({s["dedupe_key"] for s in engine.sent if s["channel_id"] == "li"}) == 1
    li, th = links.actions(link["id"])
    assert (li["status"], li["scheduled_for"], li["post_id"]) == ("scheduled", tomorrow.isoformat(), "p9")
    assert th["status"] == "dropped" and "No time left" in th["note"]
    assert links.taken(day) == {} and links.taken(tomorrow) == {"li": 1}
    assert links.get_link(link["id"])["last_run"]  # the engine answered, so the run counts


async def test_offer_ended_posts_nothing_and_notifies(store, settings, links, engine, monkeypatch):
    job_id, link = await started(store, settings, links)
    await finish(store, settings, job_id, plan(post("li"), offer_ended=True, ended_reason="The page says it closed."))
    link = links.get_link(link["id"])
    assert link["status"] == "ended" and link["status_reason"] == "The page says it closed."
    assert not engine.sent and links.actions(link["id"]) == []
    (notice,) = links.unsent_notices()
    assert "ended" in notice["text"] and "closed" in notice["text"]

    bot = TelegramBot(store, settings.model_copy(update={"telegram_bot_token": SecretStr("1:token")}))
    sent: list[str] = []
    engine.route(url__startswith="https://api.telegram.org/").mock(
        side_effect=lambda request: (
            sent.append(json.loads(request.content)["text"]),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        )[1]
    )
    monkeypatch.setattr(bot.tg, "owner", lambda: (1, 4242))
    monkeypatch.setattr(bot.ctx.settings, "telegram_summary_hour", 24)  # no morning summary or weekly review here
    await bot.notifier.tick(bot.api())
    await bot.notifier.tick(bot.api())  # told once
    assert len(sent) == 1 and "Example Panel" in sent[0] and "closed" in sent[0]

    # Queuing the link again from the template makes it active again.
    await started(store, settings, links)
    assert links.get_link(link["id"])["status"] == "active"


async def test_sharing_not_allowed_pauses(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await finish(store, settings, job_id, plan(post("li"), brief={**BRIEF, "public_sharing_allowed": False}))
    link = links.get_link(link["id"])
    assert link["status"] == "paused" and "public" in link["status_reason"]
    assert not engine.sent and links.actions(link["id"]) == [] and len(links.unsent_notices()) == 1
    assert store.children(job_id) == []


# ── outside places ──────────────────────────────────────────────────────────

PLACE = {"name": "Refer Codes", "url": "https://refercodes.example/add", "rules": "Referral links welcome",
         "why": "People look here for sign-up bonuses"}  # fmt: skip


async def place_run(store, settings, links, engine) -> tuple[int, int, dict[str, Any]]:
    """A finished run that planned one outside place. Returns (run, place job, link)."""
    job_id, link = await started(store, settings, links)
    links.upsert_link("https://example.org/r/other", how_often="every day", profiles=[])
    affiliate.AffiliateMailbox(store).save(
        {"address": "agent@example.com", "imap_host": "imap.example.com", "imap_port": 993}, password="pw"
    )
    await finish(store, settings, job_id, plan(place=PLACE))
    (child,) = store.children(job_id)
    return job_id, child.id, link


async def test_place_job_is_queued_and_never_opens_a_link_of_joes(store, settings, links, engine):
    job_id, child_id, link = await place_run(store, settings, links, engine)
    child = store.require(child_id)
    assert child.type == "promote_link_post" and child.parent_id == job_id and child.created_by == "affiliate"
    payload = child.payload
    assert "never_open" not in payload and payload["login_scope"] == AFFILIATE_SCOPE
    assert payload["link"] == LINK and payload["signup_email"] == "agent@example.com" and payload["listing_url"] == ""
    assert payload["programme"] == "Example Panel" and payload["rules"] == "Referral links welcome"
    (target,) = PromotionStore(store).for_promotion(job_id)
    assert target["kind"] == "listing" and target["status"] == "queued" and target["job_id"] == child_id
    assert target["id"] == payload["target_id"]
    (action,) = links.actions(link["id"])
    assert action["kind"] == "listing" and action["status"] == "scheduled" and action["place_name"] == "Refer Codes"
    assert links.action_for_child(child_id)["id"] == action["id"] == payload["action_id"]
    (place,) = links.places()
    assert place["rules"] == "Referral links welcome" and place["has_account"] is False

    spec = TASKS["promote_link_post"]
    deps = SimpleNamespace(payload=spec.payload_model.model_validate(payload), store=store)
    assert b._own_link(deps, LINK) == b.OWN_LINK and b._scope(deps) == AFFILIATE_SCOPE  # type: ignore[arg-type]
    # The list is read from the notebook at each check: Joe's other links, and one saved after the job was queued.
    assert b._own_link(deps, "http://www.example.org/r/other#top") == b.OWN_LINK  # type: ignore[arg-type]
    assert b._own_link(deps, "https://late.example/join") == ""  # type: ignore[arg-type]
    links.set_status(links.upsert_link("https://late.example/join?ref=9", how_often="every day", profiles=[])["id"],
                     "paused")  # fmt: skip
    assert b._own_link(deps, "https://late.example/join") == b.OWN_LINK  # type: ignore[arg-type]
    prompt = spec.render_prompt(deps.payload)
    assert "Sam Example" in prompt and "agent@example.com" in prompt and LINK in prompt
    assert spec.limits() == (150, 60) and TASKS["promote_link"].limits() == (60, 45)
    assert {"save_new_login", "check_inbox", "ask_joe", "type_text"} <= set(spec.tool_names)
    planner_tools = set(TASKS["promote_link"].tool_names)
    assert "ask_grok" in planner_tools and not planner_tools & {"type_text", "save_new_login", "type_saved_login"}


async def test_new_signup_is_skipped_when_switched_off(store, settings, links, engine, config, monkeypatch):
    job_id, link = await started(store, settings, links)
    cfg = config.model_copy(update={"max_new_signups_per_run": 0})
    monkeypatch.setattr(affiliate, "load_config", lambda path=None: cfg)
    await finish(store, settings, job_id, plan(place=PLACE))
    (action,) = links.actions(link["id"])
    assert action["kind"] == "listing" and action["status"] == "skipped" and "sign-up" in action["note"]
    assert store.children(job_id) == [] and PromotionStore(store).for_promotion(job_id) == []


async def test_place_finish_updates_action_and_place(store, settings, links, engine):
    job_id, child_id, link = await place_run(store, settings, links, engine)
    result = {"status": "posted", "url": "https://refercodes.example/l/77", "note": "Listed it.", "login_used": ""}
    store.finish(child_id, result)
    await link_place_finished(Finish(store, settings, store.require(child_id), "done", output=result))
    (action,) = links.actions(link["id"])
    assert (action["status"], action["result_url"], action["note"]) == ("posted", result["url"], "Listed it.")
    (place,) = links.places()
    assert place["has_account"] is True and place["last_used"]
    assert links.get_link(link["id"])["listings"] == 1
    # The next run's listing at the same place updates that one, and is not a new sign-up.
    again = queue_link(store, created_by=SCHEDULE)
    await finish(store, settings, again, plan(place=PLACE, brief=None))
    assert store.children(again)[0].payload["listing_url"] == result["url"]


async def test_place_that_needs_joe_then_is_skipped(store, settings, links, engine):
    job_id, child_id, link = await place_run(store, settings, links, engine)
    need = b.NeedsJoe("Refer Codes", "https://refercodes.example/verify", "Type the code sent to your phone")
    await link_place_finished(Finish(store, settings, store.require(child_id), "needs_you", need=need))
    (target,) = PromotionStore(store).needing_joe()  # the same card and Done button as an event's place
    (action,) = links.actions(link["id"])
    assert action["status"] == "needs_you" and "phone" in action["note"]
    assert "Waiting for you: Refer Codes" in links.weekly_summary(now() - timedelta(days=7))
    assert store.require(child_id).payload["resumed_after_joe"] is True
    await target_skip(store, target["id"])  # Joe's Skip button only knows the place row

    async with client_for(store, settings) as client:
        detail = (await client.get(f"/api/affiliate/links/{link['id']}")).json()
    assert detail["actions"][0]["status"] == "skipped" and detail["actions"][0]["where"] == "Refer Codes"


async def test_link_paused_or_ended_during_the_run_sends_nothing_out(store, settings, links, engine):
    for stopped in ("paused", "ended"):
        job_id, link = await started(store, settings, links)  # active when it started
        links.set_status(link["id"], stopped, "Stopped by you.")
        await finish(store, settings, job_id, plan(post("li"), place=PLACE))
        assert not engine.sent and not links.actions(link["id"]) and not store.children(job_id)
        after = links.get_link(link["id"])
        assert after["status"] == stopped and after["last_run"] is None  # the run doesn't count as done
        kept = [n["kind"] for n in links.notes(link["id"]) if n["job_id"] == job_id]
        assert sorted(kept) == ["ideas", "learned", "next"]  # what the run learned is still in the notebook


async def test_place_job_for_a_link_paused_since_is_cancelled(store, settings, links, engine):
    job_id, child_id, link = await place_run(store, settings, links, engine)
    on_start = TASKS["promote_link_post"].on_start
    assert on_start is not None
    links.set_status(link["id"], "paused", "Paused by you.")
    reason = await on_start(store, store.require(child_id), None, settings)
    assert reason and "paused" in reason  # a returned message cancels the job before it opens anything
    (target,) = PromotionStore(store).for_promotion(job_id)
    (action,) = links.actions(link["id"])
    assert target["status"] == action["status"] == "skipped" and "paused" in action["note"] and reason in target["note"]

    links.set_status(link["id"], "active")
    assert await on_start(store, store.require(child_id), None, settings) is None
    assert PromotionStore(store).for_promotion(job_id)[0]["status"] == "working"


class JoesChrome:
    """The shared browser, as far as a job that hands its page to Joe needs it."""

    def __init__(self) -> None:
        self.tabs: dict[str, Any] = {}

    async def page(self, owner: str) -> Any:
        return self.tabs.setdefault(owner, SimpleNamespace(url="https://refercodes.example/verify"))

    async def hand_over(self, src: str, dst: str, url: str) -> tuple[Any, bool]:
        self.tabs[dst] = self.tabs.pop(src)
        return self.tabs[dst], True

    async def release(self, owner: str) -> None:
        self.tabs.pop(owner, None)

    def visited(self, owner: str) -> list[str]:
        return []


async def test_place_job_asks_joe_and_done_puts_it_back(store, settings, links, engine):
    """The worker runs the place job; it asks Joe; Telegram sends the same card as for an event; Done restarts it."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from task_agent.promotion import target_done
    from task_agent.worker import need_owner_for, run_job

    job_id, child_id, link = await place_run(store, settings, links, engine)
    asks = FunctionModel(
        lambda messages, info: ModelResponse(
            parts=[ToolCallPart("ask_joe", {"site_name": "Refer Codes", "what_joe_must_do": "Type the phone code"})]
        )
    )
    chrome = JoesChrome()
    child = store.claim_next()
    assert child.id == child_id and await run_job(child, store, settings, asks, browser=chrome) == "needs_you"
    (target,) = PromotionStore(store).needing_joe()
    assert target["need_reason"] == "Type the phone code" and f"login:need-{target['id']}" in chrome.tabs
    assert need_owner_for(store.require(child_id), store) == f"need-{target['id']}"
    assert links.actions(link["id"])[0]["status"] == "needs_you"

    bot = TelegramBot(store, settings.model_copy(update={"telegram_bot_token": SecretStr("1:token")}))
    cards: list[dict] = []
    engine.route(url__startswith="https://api.telegram.org/").mock(
        side_effect=lambda request: (
            cards.append(json.loads(request.content)),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        )[1]
    )
    await bot.notifier.need_cards(bot.api(), 4242)
    (card,) = cards
    assert "Refer Codes needs you" in card["text"] and "Type the phone code" in card["text"]
    assert card["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"need:{target['id']}:d"

    await target_done(store, target["id"], chrome)
    again = store.require(child_id)
    assert again.status == "queued" and again.payload["resumed_after_joe"] is True and not chrome.tabs
    sync_listings(links, store, link["id"])
    assert links.actions(link["id"])[0]["status"] == "scheduled"


# ── a run from start to end ─────────────────────────────────────────────────


async def test_dead_link_skips_run_until_tomorrow(store, settings, links):
    job_id = queue_link(store)
    with respx.mock() as pages:
        pages.get(LINK).mock(return_value=httpx.Response(404, html="gone"))
        reason = await link_starting(store, store.require(job_id), None, settings)
    assert reason and "didn't load" in reason
    link = links.find_link(LINK)
    assert link["status"] == "active" and link["last_run"] is None
    assert datetime.fromisoformat(link["next_run"]).astimezone(links.tz).date() == today(links) + timedelta(days=1)
    with respx.mock() as pages:
        pages.get(LINK).mock(side_effect=httpx.ConnectError("down"))
        assert "didn't load" in await link_starting(store, store.require(job_id), None, settings)


async def test_scheduled_run_for_a_paused_link_is_cancelled(store, settings, links):
    _, link = await started(store, settings, links)
    links.set_status(link["id"], "paused")
    job_id = queue_link(store, created_by=SCHEDULE, profiles="")
    reason = await link_starting(store, store.require(job_id), None, settings)
    assert reason and "paused" in reason
    link = links.get_link(link["id"])
    assert link["status"] == "paused" and link["profiles"] == ["li", "th"]  # a scheduled run changes nothing


async def test_whole_run_with_a_scripted_model(store, settings, links, engine):
    from pydantic_ai import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from task_agent.worker import run_job

    prompts: list[str] = []
    engine.get(LINK).mock(return_value=httpx.Response(200, html=f"<p>{OFFER}</p>"))
    engine.post(f"{SE}/ask").mock(return_value=httpx.Response(200, json={"answer": "Try a question.", "model": "g"}))
    engine.get(f"{SE}/posts/p0").mock(
        return_value=httpx.Response(
            200, json={"post": {"status": "published"}, "metrics": [{"id": 9, "views": 120, "likes": 3, "saves": 1}]}
        )
    )
    old = links.upsert_link(LINK, how_often="every day", profiles=["li", "th"])
    links.save_brief(old["id"], BRIEF, "Example Panel")
    links.add_note(old["id"], None, "learned", "Question posts do best")
    links.add_action(old["id"], None, kind="post", channel_id="li", status="scheduled", post_id="p0",
                     text="An older post", scheduled_for=today(links) - timedelta(days=2))  # fmt: skip
    job_id = queue_link(store)
    store.claim_next()

    def model(messages, info: AgentInfo) -> ModelResponse:
        text = str(messages)
        if not prompts:
            prompts.append(text)
            return ModelResponse(parts=[ToolCallPart("ask_grok", {"question": "A fresh angle?"})])
        wrong = "isn't free today" not in text
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, plan(post("ig" if wrong else "th", text="Short."), brief=None))
            ]
        )

    assert await run_job(store.require(job_id), store, settings, FunctionModel(model)) == "done"
    first = prompts[0]
    assert "Question posts do best" in first and "120 views" in first and "$50 bonus" in first
    assert "Threads: sam" in first and "#ad" in first and "Example Panel" in first and "1 saves" not in first
    assert [s["channel_id"] for s in engine.sent] == ["th"]
    older = links.actions(old["id"])[0]
    assert older["status"] == "published" and older["metrics"] == [{"views": 120, "likes": 3}]


# ── the schedule ────────────────────────────────────────────────────────────


def make_due(store, link_id: int) -> None:
    with store._connect() as db:
        db.execute("UPDATE affiliate_links SET next_run = ? WHERE id = ?", (iso(now() - timedelta(hours=1)), link_id))


def test_schedule_queues_due_link_once(store, settings, links):
    worker = Worker(store, settings, browser=object())  # type: ignore[arg-type]
    link = links.upsert_link(LINK, about="Paid studies", how_often="every week", profiles=["li"])
    assert worker.queue_due_links() == []  # a link just saved waits for tomorrow morning
    make_due(store, link["id"])
    (job_id,) = worker.queue_due_links()
    assert worker.queue_due_links() == []  # a restart or the next check never queues it again
    job = store.require(job_id)
    assert job.type == "promote_link" and job.created_by == SCHEDULE
    assert job.idempotency_key == f"affiliate:{link['id']}:{today(links).isoformat()}"
    assert job.payload["link"] == LINK and job.payload["profiles"] == ["li"]
    assert job.payload["how_often"] == "every week" and job.template_values["profiles"] == "li"
    store.mark_cancelled(job_id)
    assert worker.queue_due_links() == []  # still one run a day
    links.set_status(link["id"], "paused")
    with store._connect() as db:
        db.execute("DELETE FROM agent_jobs")
    assert worker.queue_due_links() == []  # paused links never run


def test_schedule_moves_link_when_no_profile_free(store, settings, links):
    worker = Worker(store, settings, browser=object())  # type: ignore[arg-type]
    busy = links.upsert_link(LINK, how_often="every day", profiles=["li"])
    none = links.upsert_link("https://example.org/r/none", how_often="every day", profiles=[])
    other = links.upsert_link("https://example.org/r/zzz", how_often="every day", profiles=["li"])
    links.add_action(other["id"], None, kind="post", channel_id="li", scheduled_for=today(links), status="scheduled")
    make_due(store, busy["id"])
    make_due(store, none["id"])
    (job_id,) = worker.queue_due_links()
    assert store.require(job_id).payload["link"] == none["link"]  # no profiles: it still runs, for outside places
    busy = links.get_link(busy["id"])
    assert datetime.fromisoformat(busy["next_run"]).astimezone(links.tz).date() == today(links) + timedelta(days=1)
    assert busy["last_run"] is None  # so it goes ahead of the links that posted today


def test_schedule_survives_a_broken_settings_file(store, settings, monkeypatch):
    def broken(path=None):
        raise affiliate.AffiliateError("The affiliate settings file needs fixing: run_hour")

    monkeypatch.setattr(affiliate, "load_config", broken)
    assert Worker(store, settings, browser=object()).queue_due_links() == []  # type: ignore[arg-type]


# ── the admin API ───────────────────────────────────────────────────────────


def client_for(store, settings) -> httpx.AsyncClient:
    ctx = AppContext.build(store, settings.model_copy(update={"task_agent_api_key": SecretStr("k")}))
    transport = httpx.ASGITransport(app=create_app(ctx))
    return httpx.AsyncClient(transport=transport, base_url="http://agent", headers={"x-api-key": "k"})


async def test_links_api_list_detail_pause_resume_frequency(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await finish(store, settings, job_id, plan(post("li"), referrals=2))
    link_keys = {
        "id", "link", "programme", "about", "my_experience", "how_often", "profiles", "status", "status_reason",
        "last_run", "next_run", "referrals", "paid_referrals", "posts", "listings",
    }  # fmt: skip
    async with client_for(store, settings) as client:
        listed = (await client.get("/api/affiliate/links")).json()
        assert listed["frequencies"] == list(EXAMPLE["frequencies"])
        (row,) = listed["links"]
        assert set(row) == link_keys and row["link"] == LINK and row["profiles"] == ["li", "th"]
        assert row["posts"] == 1 and row["referrals"] == 2 and row["programme"] == "Example Panel"

        detail = (await client.get(f"/api/affiliate/links/{link['id']}")).json()
        assert set(detail) == {"link", "brief", "notes", "actions", "results", "places"}
        assert detail["link"] == row and detail["brief"]["joe_gets"] == "$50 per person"
        assert [n["kind"] for n in detail["notes"]] == ["learned", "ideas", "next"]
        assert set(detail["notes"][0]) == {"kind", "text", "created_at", "job_id"}
        (action,) = detail["actions"]
        assert set(action) == {"id", "kind", "where", "angle", "format", "tone", "text", "link_in", "scheduled_for",
                               "status", "note", "result_url", "metrics", "created_at", "job_id"}  # fmt: skip
        assert action["where"] == "Linkedin: Sam Example" and action["status"] == "scheduled"
        assert detail["results"] == [{"day": today(links).isoformat(), "referrals": 2, "paid_referrals": None}]
        assert detail["places"] == []

        paused = (await client.post(f"/api/affiliate/links/{link['id']}", json={"status": "paused"})).json()
        assert paused["link"]["status"] == "paused" and set(paused["link"]) == link_keys
        resumed = await client.post(f"/api/affiliate/links/{link['id']}", json={"status": "active"})
        assert resumed.json()["link"]["status"] == "active"
        weekly = await client.post(f"/api/affiliate/links/{link['id']}", json={"how_often": "every week"})
        assert weekly.json()["link"]["how_often"] == "every week"
        next_run = datetime.fromisoformat(weekly.json()["link"]["next_run"]).astimezone(links.tz)
        assert next_run.date() == today(links) + timedelta(days=7)
        for bad, code in (({"how_often": "hourly"}, 400), ({"status": "ended"}, 422), ({}, 400)):
            assert (await client.post(f"/api/affiliate/links/{link['id']}", json=bad)).status_code == code
        assert (await client.get("/api/affiliate/links/999")).status_code == 404

        job = (await client.get(f"/api/jobs/{job_id}")).json()["job"]
        assert job["promotion"]["targets"] == []  # an affiliate run shows its places like an event promotion
        templates = (await client.get("/api/templates")).json()
        mine = next(t for t in templates["templates"] if t["key"] == "promote-affiliate-link")
        profiles = next(f for f in mine["fields"] if f["name"] == "profiles")
        assert profiles["multiple"] is True and profiles["default"] == "li,th" and len(profiles["options"]) == 3
        assert "promote_link" in {t["type"] for t in templates["task_types"]}
        # Nothing ticked on the form: the job has no profiles, and its saved values say so for Edit and Clone.
        made = await client.post(
            "/api/jobs", json={"template_key": "promote-affiliate-link", "values": {"link": LINK, "profiles": ""}}
        )
        queued = (await client.get(f"/api/jobs/{made.json()['job']['id']}")).json()["job"]
        assert queued["payload"]["profiles"] == [] and queued["template_values"]["profiles"] == ""


# ── Telegram ────────────────────────────────────────────────────────────────


async def test_weekly_review_has_affiliate_section(store, settings, links, engine):
    job_id, link = await started(store, settings, links)
    await finish(store, settings, job_id, plan(post("li")))
    bot = TelegramBot(store, settings.model_copy(update={"telegram_bot_token": SecretStr("1:token")}))
    sent: list[str] = []
    engine.route(url__startswith="https://api.telegram.org/").mock(
        side_effect=lambda request: (
            sent.append(json.loads(request.content)["text"]),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        )[1]
    )
    engine.get(f"{SE}/analytics/weekly-review").mock(
        return_value=httpx.Response(200, json={"text": "Shop review", "actions": []})
    )
    engine.get(f"{SE}/mentions/visits").mock(return_value=httpx.Response(200, json={"rows": []}))  # quiet week
    assert await bot.notifier.weekly_review(bot.api(), 4242, force=True)
    assert sent[0] == "Shop review" and len(sent) == 2
    assert sent[1].startswith("Affiliate links this week") and "Example Panel" in sent[1] and "1 post" in sent[1]

    # A finished place job is Joe's business only through the weekly review: no "task finished" message.
    child, _ = store.enqueue("promote_link_post", "Example Panel → Refer Codes", {}, [], parent_id=job_id)
    store.fail(child, "The site refused")
    bot.tg.set("since_task_finished", iso(now() - timedelta(hours=1)))
    await bot.notifier.task_updates(bot.api(), 4242)
    assert len(sent) == 2
