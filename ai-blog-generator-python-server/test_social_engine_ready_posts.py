"""Ready-made posts: text written outside the engine (the Task Agent's affiliate posts) goes out as written,
on a time the engine picks. Nothing here publishes: the brand uses the dry-run publisher and models are stubbed."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pydantic
import pytest

import db
from db import models as models_db
from db.social_engine import config_store
from db.social_engine import jobs as job_store
from db.social_engine import posts as post_store
from routes.social_engine import overview as overview_routes
from routes.social_engine import ready_posts as routes
from services.social_engine.brands import read_brand_file
from services.social_engine.errors import ConfigurationError, ValidationError
from services.social_engine.models import READY_TEXT
from services.social_engine.pipeline import actions, media_sources, problems
from services.social_engine.pipeline.publish import publish_post
from services.social_engine.publishers import dry_run
from services.social_engine.scheduling.slots import SlotPlanner
from services.social_engine.settings import EngineSettings, load_settings, save_settings

LINK = "https://example.com/r/abc?x=1&y=2"
TEXT = f"I use this every week.\n\n{LINK}"
ZONE = ZoneInfo("Europe/London")
GAP_MINUTES = 120
DAILY_CAP = 5   # ready-made posts per channel per day, unless a test sets its own


def _tomorrow() -> str:
    """Tests post tomorrow: the whole posting window is still ahead, whatever time they run."""
    return (datetime.now(ZONE) + timedelta(days=1)).date().isoformat()


def _at(hhmm: str) -> int:
    return int(datetime.fromisoformat(f"{_tomorrow()}T{hhmm}").replace(tzinfo=ZONE).timestamp())


async def _brand(store_id: str, **settings) -> None:
    schedule = {"timezone": "Europe/London", "min_gap_minutes": GAP_MINUTES, **settings.pop("schedule", {})}
    ready = {"posts_per_channel_per_day": DAILY_CAP, **settings.pop("ready_posts", {})}
    await save_settings(store_id, {"publisher": "dry_run", "schedule": schedule, "ready_posts": ready, **settings})
    for cid, provider in (("li", "linkedin"), ("ig", "instagram"), ("gmb", "gmb")):
        await config_store.upsert_channel_from_publisher(store_id, {
            "channel_id": cid, "provider": provider, "name": provider.title(),
        })


async def _send(store_id: str, **fields) -> dict:
    return await routes.create_ready_post(routes.ReadyPostRequest(**{
        "store_id": store_id, "channel_id": "li", "text": TEXT, "day": _tomorrow(), **fields,
    }))


async def _brand_post(store_id: str, when: int) -> str:
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "quote", "status": "approved", "scheduled_at": when,
    })
    await post_store.replace_targets(store_id, post_id, [
        {"channel_id": "li", "provider": "linkedin", "caption": "Hello", "scheduled_at": when},
    ])
    return post_id


async def _ready_posts(store_id: str) -> list[dict]:
    return [p for p in await post_store.list_posts(store_id, limit=50) if p["rule_type"] == "ready"]


async def _publish_jobs(post_id: str) -> list[dict]:
    return [j for j in await job_store.list_jobs(job_type="post.publish", limit=50)
            if j.get("correlation_id") == post_id]


@pytest.mark.asyncio
async def test_ready_post_is_approved_with_exact_text(se_db):
    await _brand(se_db)
    result = await _send(se_db, first_comment=f"The link again: {LINK}")
    assert result["ok"] is True and result["picture"] is False and result["warnings"] == []

    post = await post_store.get_post(se_db, result["post_id"])
    assert (post["status"], post["rule_type"], post["content_type"], post["publish_mode"]) == (
        "approved", "ready", READY_TEXT, "schedule")
    assert post["options"]["raw_links"] is True
    [target] = post["targets"]
    assert target["channel_id"] == "li" and target["caption"] == TEXT
    assert target["first_comment"] == f"The link again: {LINK}" and target["link_url"] == ""
    assert target["scheduled_at"] == post["scheduled_at"] == result["scheduled_at"]
    local = datetime.fromtimestamp(result["scheduled_at"], ZONE)
    assert local.date().isoformat() == _tomorrow() and "08:00" <= f"{local:%H:%M}" < "21:00"
    assert len(await _publish_jobs(post["id"])) == 1


@pytest.mark.asyncio
async def test_link_is_published_unchanged(se_db, monkeypatch):
    await _brand(se_db, postiz={"short_links": True}, utm={"enabled": True})
    result = await _send(se_db)
    plans = []
    real = dry_run.build_create_payload

    def spy(post, **kwargs):
        plans.append((post, real(post, **kwargs)))
        return plans[-1][1]

    monkeypatch.setattr(dry_run, "build_create_payload", spy)
    assert (await publish_post(se_db, result["post_id"]))["created"] == 1
    [(request, plan)] = plans
    assert request.short_links is False and plan.body["shortLink"] is False
    assert request.targets[0].caption == TEXT
    assert plan.body["posts"][0]["value"][0]["content"] == TEXT     # query string kept, no UTM, not shortened

    # A post the engine wrote itself still follows the brand's short-link setting.
    other = await _brand_post(se_db, _at("15:00") if abs(_at("15:00") - result["scheduled_at"]) > 3600 else _at("18:00"))
    assert (await publish_post(se_db, other))["created"] == 1
    assert plans[-1][0].short_links is True and plans[-1][1].body["shortLink"] is True


@pytest.mark.asyncio
async def test_text_over_channel_limit_is_refused(se_db):
    await _brand(se_db)
    with pytest.raises(ValidationError, match="3000"):
        await _send(se_db, text="x" * 3001)                      # LinkedIn's own limit
    await config_store.set_channel_rules(se_db, "li", max_length=100, rules="", settings_schema={})
    with pytest.raises(ValidationError, match="100"):
        await _send(se_db, text="x" * 101)                       # this channel's tighter limit
    with pytest.raises(ValidationError):
        await _send(se_db, text="   ")
    assert await _ready_posts(se_db) == []


@pytest.mark.asyncio
async def test_first_comment_refused_where_unsupported(se_db):
    await _brand(se_db)
    with pytest.raises(ValidationError, match="comment"):
        await _send(se_db, channel_id="gmb", first_comment=LINK)
    assert (await _send(se_db, channel_id="gmb"))["ok"] is True     # the same post without one is fine


@pytest.mark.asyncio
async def test_unknown_or_disabled_channel_is_refused(se_db):
    await _brand(se_db)
    with pytest.raises(ValidationError):
        await _send(se_db, channel_id="nobody")
    await config_store.update_channel_preferences(se_db, "li", enabled=False)
    with pytest.raises(ValidationError):
        await _send(se_db)
    with pytest.raises(ValidationError, match="2026-12-31"):
        await _send(se_db, channel_id="gmb", day="tomorrow")
    assert await _ready_posts(se_db) == []


@pytest.mark.asyncio
async def test_no_time_left_today(se_db):
    await _brand(se_db, schedule={"min_gap_minutes": 1440})      # a day's gap: one post fills the day
    await _brand_post(se_db, _at("14:00"))
    result = await _send(se_db)
    assert result["ok"] is False and result["reason"] == "no_time" and result["message"]
    assert await _ready_posts(se_db) == []

    past = await _send(se_db, channel_id="gmb", day="2020-01-01")
    assert past["ok"] is False and past["reason"] == "no_time"


@pytest.mark.asyncio
async def test_ready_post_ignores_brand_daily_cap(se_db):
    await _brand(se_db, schedule={"posts_per_channel_per_day": 1})
    await config_store.update_channel_preferences(se_db, "li", cadence={"max_per_day": 1})
    await _brand_post(se_db, _at("14:00"))                       # the brand's one post of the day
    result = await _send(se_db)
    assert result["ok"] is True
    assert datetime.fromtimestamp(result["scheduled_at"], ZONE).date().isoformat() == _tomorrow()
    assert abs(result["scheduled_at"] - _at("14:00")) >= GAP_MINUTES * 60

    second = await _send(se_db)                                  # ready posts keep the gap from each other too
    assert second["ok"] is True
    assert abs(second["scheduled_at"] - result["scheduled_at"]) >= GAP_MINUTES * 60


@pytest.mark.asyncio
async def test_ready_post_leaves_brand_slot_free(se_db):
    await _brand(se_db, schedule={"posts_per_channel_per_day": 1})
    result = await _send(se_db)
    start, end = _at("00:00"), _at("00:00") + 86400
    assert await post_store.capacity_targets(se_db, start, end) == []
    [held] = await post_store.capacity_targets(se_db, start, end, include_ready=True)
    assert held["post_id"] == result["post_id"]

    settings = await load_settings(se_db)
    planner = SlotPlanner(settings.schedule, [await config_store.get_channel(se_db, "li")],
                          await post_store.capacity_targets(se_db, start, end))
    assert planner.next_slot(["li"], day=datetime.fromisoformat(_tomorrow()).date()) is not None


@pytest.mark.asyncio
async def test_same_dedupe_key_returns_same_post(se_db):
    await _brand(se_db)
    first = await _send(se_db, dedupe_key="link-7:2026-12-12:li")
    again = await _send(se_db, dedupe_key="link-7:2026-12-12:li", text="Something else entirely")
    assert again == first and first["ok"] is True
    [post] = await _ready_posts(se_db)
    assert (await post_store.get_post(se_db, post["id"]))["targets"][0]["caption"] == TEXT
    assert len(await _publish_jobs(post["id"])) == 1
    assert (await _send(se_db, dedupe_key="link-8:2026-12-12:li"))["post_id"] != first["post_id"]

    # A retry learns "already sent" even when the profile has been switched off since.
    await config_store.update_channel_preferences(se_db, "li", enabled=False)
    assert await _send(se_db, dedupe_key="link-7:2026-12-12:li") == first
    assert len(await _publish_jobs(post["id"])) == 1


@pytest.mark.asyncio
async def test_picture_model_unset_goes_without(se_db):
    await _brand(se_db)
    result = await _send(se_db, image_prompt="A tidy desk with a laptop")
    assert result["ok"] is True and result["picture"] is False
    assert len(result["warnings"]) == 1 and "ready_posts.image_model_id" in result["warnings"][0]
    assert (await post_store.get_post(se_db, result["post_id"]))["targets"][0]["media_ids"] == []


@pytest.mark.asyncio
async def test_media_required_without_picture_is_refused(se_db):
    await _brand(se_db)
    with pytest.raises(ValidationError, match="picture"):
        await _send(se_db, channel_id="ig")
    with pytest.raises(ValidationError, match="ready_posts.image_model_id"):
        await _send(se_db, channel_id="ig", image_prompt="A tidy desk")   # asked for, but no model is set
    assert await _ready_posts(se_db) == []


@pytest.mark.asyncio
async def test_picture_comes_from_the_other_brands_models_page(se_db, tmp_path, monkeypatch):
    import providers

    await db.upsert_store({"id": "joebains", "name": "Joe Bains", "myshopify_domain": "", "custom_domain": "joebains.com",
                           "client_id": "", "client_secret": "", "default_blog_handle": "", "default_author": "",
                           "sort_order": 60})
    await _brand("joebains")
    model_id = await models_db.upsert_model({
        "store_id": se_db, "name": "grok-image", "provider": "openai", "model_type": "image",
        "model_name": "grok-image", "api_key": "test-key", "endpoint": "https://api.x.test/v1", "extra_json": "{}",
        "priority": 0, "is_active": 1})
    await save_settings("joebains", {"ready_posts": {"models_store_id": se_db, "image_model_id": model_id}})
    asked = []

    class _FakeImages:
        async def generate_images(self, prompt: str, count: int = 1) -> list[str]:
            asked.append(prompt)
            return ["https://img.test/a.jpg"]

    async def _download(sctx, url, *, post_id, **_):
        path = tmp_path / f"{post_id}.jpg"
        path.write_bytes(b"jpeg")
        return str(path), 4, "sha", "image/jpeg"

    monkeypatch.setattr(providers, "get_image_provider", lambda record: _FakeImages())
    monkeypatch.setattr(media_sources, "_download", _download)
    result = await _send("joebains", channel_id="ig", image_prompt="A tidy desk")
    assert result["ok"] is True and result["picture"] is True and result["warnings"] == []
    assert asked == ["A tidy desk"]
    post = await post_store.get_post("joebains", result["post_id"])
    [asset] = post["media"]
    assert post["targets"][0]["media_ids"] == [asset["id"]] and Path(asset["path"]).name == f"{post['id']}.jpg"

    # The brand's own backup image model still has to be the brand's own.
    await save_settings("joebains", {"postiz": {"image_fallback_model_id": model_id}})
    from services.social_engine.context import load_store_context
    with pytest.raises(ConfigurationError):
        await media_sources.fallback_image(await load_store_context("joebains"), prompt="x", post_id="post_x")


@pytest.mark.asyncio
async def test_regenerate_refused_for_ready_post(se_db):
    await _brand(se_db)
    result = await _send(se_db)
    with pytest.raises(ValidationError, match="written outside the engine"):
        await actions.regenerate(se_db, result["post_id"])
    post = await post_store.get_post(se_db, result["post_id"])
    assert post["status"] == "approved" and post["targets"][0]["caption"] == TEXT


@pytest.mark.asyncio
async def test_ask_without_model_is_configuration_error(se_db):
    await _brand(se_db)
    with pytest.raises(ConfigurationError, match="ready_posts.ask_model_id"):
        await routes.ask(routes.AskRequest(store_id=se_db, question="What angle works?"))
    with pytest.raises(pydantic.ValidationError):
        routes.AskRequest(store_id=se_db, question="x" * 4001)


@pytest.mark.asyncio
async def test_ask_returns_answer(se_db, monkeypatch):
    import providers

    await _brand(se_db)
    model_id = await models_db.upsert_model({
        "store_id": se_db, "name": "grok-latest", "provider": "openai", "model_type": "text",
        "model_name": "grok-latest", "api_key": "test-key", "endpoint": "https://api.x.test/v1", "extra_json": "{}",
        "priority": 0, "is_active": 1})
    await save_settings(se_db, {"ready_posts": {"ask_model_id": model_id}})
    seen = []

    class _FakeText:
        async def generate_raw(self, prompt: str, system_prompt: str = "") -> str:
            seen.append((prompt, system_prompt))
            return "Lead with what you were paid."

    monkeypatch.setattr(providers, "get_text_provider", lambda record: _FakeText())
    answer = await routes.ask(routes.AskRequest(store_id=se_db, question="What angle works?", system="Be brief."))
    assert answer == {"answer": "Lead with what you were paid.", "model": "grok-latest"}
    assert seen == [("What angle works?", "Be brief.")]      # the question as asked: no JSON instruction added


@pytest.mark.asyncio
async def test_channels_view_has_limits(se_db):
    await _brand(se_db)
    await config_store.set_channel_rules(se_db, "li", max_length=1000, rules="", settings_schema={})
    rows = {c["channel_id"]: c for c in (await overview_routes.channels(store_id=se_db))["channels"]}
    assert rows["li"]["max_length"] == 1000 and rows["ig"]["max_length"] == 2200
    assert rows["li"]["supports_comments"] is True and rows["gmb"]["supports_comments"] is False
    assert rows["ig"]["media_required"] is True and rows["li"]["media_required"] is False
    assert rows["li"]["network"]["max_length"] == 3000 and rows["li"]["provider"] == "linkedin"   # existing keys


@pytest.mark.asyncio
async def test_ready_made_type_is_labelled_but_not_offered_in_pickers(se_db):
    await _brand(se_db)
    from services.social_engine.models import CONTENT_TYPE_LABELS, ContentType

    assert CONTENT_TYPE_LABELS[READY_TEXT] and READY_TEXT not in set(ContentType)
    assert READY_TEXT not in (await overview_routes.get_settings(store_id=se_db))["content_types"]


def test_the_joebains_brand_file_names_its_ready_post_models():
    brand = read_brand_file(Path(__file__).parent / "brands" / "joebains.json")
    ready = EngineSettings.model_validate(brand.settings).ready_posts
    assert ready.models_store_id and ready.image_model_id and ready.ask_model_id
    assert ready.posts_per_channel_per_day == 1      # one ad per profile per day: more gets personal accounts flagged
    assert EngineSettings().ready_posts.model_dump() == {
        "models_store_id": "", "image_model_id": "", "ask_model_id": "", "posts_per_channel_per_day": None}


# ------------------------------------------------------- one day, and a cap on it

@pytest.mark.asyncio
async def test_ready_posts_per_channel_per_day_are_capped(se_db):
    await _brand(se_db, ready_posts={"posts_per_channel_per_day": 1})
    first = await _send(se_db, dedupe_key="ad-1")
    assert first["ok"] is True
    post = await post_store.get_post(se_db, first["post_id"])
    assert post["options"]["ready_day"] == _tomorrow()             # the day it was made for stays with the post

    second = await _send(se_db, text=TEXT + " Again.")
    assert second["ok"] is False and second["reason"] == "no_time" and second["message"]
    assert await _send(se_db, dedupe_key="ad-1") == first           # a repeat still gets the first answer
    assert (await _send(se_db, channel_id="gmb"))["ok"] is True     # the cap is per channel
    day_after = (date.fromisoformat(_tomorrow()) + timedelta(days=1)).isoformat()
    assert (await _send(se_db, day=day_after))["ok"] is True        # and per day

    [target] = post["targets"]                                      # a failed one may yet go again that day: it counts
    await post_store.update_target(target["id"], status="failed", error_type="PlatformRejected", error_message="No")
    await post_store.update_post(se_db, post["id"], status="failed")
    assert (await _send(se_db, text=TEXT + " Again."))["reason"] == "no_time"
    await actions.cancel(se_db, post["id"])                         # a cancelled one does not
    assert (await _send(se_db, text=TEXT + " Again."))["ok"] is True


@pytest.mark.asyncio
async def test_ready_posts_need_their_daily_cap_set(se_db):
    await _brand(se_db, ready_posts={"posts_per_channel_per_day": None})
    with pytest.raises(ConfigurationError, match="ready_posts.posts_per_channel_per_day"):
        await _send(se_db)
    assert await _ready_posts(se_db) == []


async def _made_for(store_id: str, post_id: str, day: date, when: int) -> str:
    """Re-date a ready-made post as if it had been made for `day` at `when`; returns its channel version's id."""
    post = await post_store.get_post(store_id, post_id)
    [target] = post["targets"]
    await post_store.update_post(store_id, post_id, options={**post["options"], "ready_day": day.isoformat()})
    await post_store.update_target(target["id"], scheduled_at=when)
    return target["id"]


@pytest.mark.asyncio
async def test_a_ready_post_whose_day_has_passed_is_failed_not_sent_on_another_day(se_db):
    await _brand(se_db)
    post_id = (await _send(se_db))["post_id"]
    yesterday = datetime.now(ZONE) - timedelta(days=1)             # as if its publish job only ran a day late
    target_id = await _made_for(se_db, post_id, yesterday.date(), int(yesterday.timestamp()))

    assert await publish_post(se_db, post_id) == {"status": "failed", "created": 0}
    post = await post_store.get_post(se_db, post_id)
    [target] = post["targets"]
    assert post["status"] == "failed" and "day it was made for" in post["error_message"]
    assert (target["status"], target["error_type"], target["scheduled_at"], target["external_id"]) == (
        "failed", "Expired", int(yesterday.timestamp()), "")
    # The problem handler leaves it failed too.
    assert (await problems.handle_failed_target(se_db, target_id, allow_ai=False))["response"] == "skipped"


@pytest.mark.asyncio
async def test_a_late_ready_post_still_goes_out_on_its_own_day(se_db):
    await _brand(se_db)
    post_id = (await _send(se_db))["post_id"]
    soon = datetime.now(ZONE) + timedelta(minutes=3)                # where the publish step puts a late post
    target_id = await _made_for(se_db, post_id, soon.date(), int(time.time()) - 600)

    assert (await publish_post(se_db, post_id))["created"] == 1
    target = await post_store.get_target(target_id)
    assert target["status"] == "scheduled" and target["scheduled_at"] > time.time()


@pytest.mark.asyncio
async def test_a_late_brand_post_is_still_sent_whatever_the_day(se_db):
    await _brand(se_db)
    post_id = await _brand_post(se_db, int(time.time()) - 86400)
    assert (await publish_post(se_db, post_id))["created"] == 1
    [target] = (await post_store.get_post(se_db, post_id))["targets"]
    assert target["status"] == "scheduled" and target["scheduled_at"] > time.time()


@pytest.mark.asyncio
async def test_a_ready_post_cannot_be_moved_to_another_day_by_hand(se_db):
    await _brand(se_db)
    result = await _send(se_db)
    with pytest.raises(ValidationError, match="day it was made for"):
        await actions.edit(se_db, result["post_id"], scheduled_at=_at("12:00") + 86400)
    with pytest.raises(ValidationError, match="day it was made for"):
        await actions.publish_now(se_db, result["post_id"])         # it was made for tomorrow
    post = await post_store.get_post(se_db, result["post_id"])
    assert post["publish_mode"] == "schedule" and post["targets"][0]["scheduled_at"] == result["scheduled_at"]

    await actions.edit(se_db, result["post_id"], scheduled_at=_at("12:00"))   # another time the same day is fine
    assert (await post_store.get_post(se_db, result["post_id"]))["targets"][0]["scheduled_at"] == _at("12:00")

    # Posts the brand planned itself move and go out whenever the owner says.
    other = await _brand_post(se_db, _at("16:00"))
    await actions.edit(se_db, other, scheduled_at=_at("16:00") + 86400)
    assert (await actions.publish_now(se_db, other))["ok"] is True
