"""Platform problems: allowance windows, learning from a used-up allowance, automatic retries, the AI's answer
for unknown problems, and moving scheduled posts out of risky times."""
from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from db.social_engine import config_store, observability
from db.social_engine import jobs as job_store
from db.social_engine import posts as post_store
from services.social_engine.pipeline import problems
from services.social_engine.pipeline.channels import poll_notifications
from services.social_engine.scheduling import allowance
from services.social_engine.scheduling.slots import ScheduleWindow, SlotPlanner
from services.social_engine.settings import ScheduleSettings, save_settings

PACIFIC = ZoneInfo("America/Los_Angeles")
LONDON = ZoneInfo("Europe/London")
QUOTA = "YouTube's daily upload quota is exhausted for today, please reschedule this post for a later time."

RULES = {
    "max_auto_retries": 2,
    "retry_max_age_days": 7,
    "retry_spacing_minutes": 30,
    "extra_posts_per_day": 1,
    "leave_alone_minutes_before_posting": 20,
    "pause_channel_after_failures": 3,
    "never_retry": ["may have already published"],
    "ignore_error_types": ["MissingInPostiz"],
    "ai": {"enabled": True, "min_retry_minutes": 15, "max_retry_minutes": 720, "remember_days": 30},
    "fix": {"max_auto_fixes": 2, "resend_after_minutes": 10, "shorten_step_percent": 10, "strip_markup": True, "clean_scheduled_markup_for": ["x"],
            "ai_rewrite": True},
    "rules": [
        {
            "key": "youtube_daily_allowance", "label": "YouTube's daily upload allowance ran out",
            "providers": ["youtube"], "match": ["daily upload quota is exhausted"], "response": "wait_for_reset",
            "allowance": {
                "resets_at": "00:00", "timezone": "America/Los_Angeles",
                "earliest_minutes_after_reset": 15, "latest_minutes_after_reset": 600,
                "floor_minutes_after_reset": 180, "ceiling_minutes_after_reset": 780,
                "safety_margin_minutes": 60, "relax_after_clean_days": 7, "relax_step_minutes": 30,
            },
        },
        {"key": "temporary_platform_error", "label": "The network had a temporary problem", "providers": [],
         "match": ["try again later"], "response": "retry_later", "retry_after_minutes": 60},
        {"key": "text_too_long", "label": "Its text was too long for the network", "providers": [],
         "match": ["post is too long"], "response": "fix_post", "fix": "shorten"},
        {"key": "no_reason_given", "label": "The network refused it without saying why", "providers": [],
         "match": ["no message from postiz", "unknown error"], "response": "retry_later",
         "retry_after_minutes": 60, "max_retries": 1},
    ],
}


@pytest.fixture(autouse=True)
def rules_file(tmp_path, monkeypatch):
    path = tmp_path / "platform_problems.json"
    path.write_text(json.dumps(RULES))
    monkeypatch.setenv(allowance.RULES_FILE_ENV, str(path))
    return path


def _window(latest: int = 600, exhausted_until: int = 0) -> allowance.AllowanceWindow:
    rule = allowance.load_rules().rules[0]
    return allowance._window(rule, {"latest": latest, "exhausted_until": exhausted_until})


def _pacific(hour: int, minute: int = 0, day: int = 16) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=PACIFIC)


# ------------------------------------------------------------------ the window

def test_shipped_rules_file_is_valid(monkeypatch):
    monkeypatch.delenv(allowance.RULES_FILE_ENV)
    rules = allowance.load_rules()
    assert rules.match("youtube", QUOTA).response == "wait_for_reset"
    assert rules.match("instagram", QUOTA) is None
    assert rules.match("instagram", "Unknown error, please try again later").response == "retry_later"


def test_window_allows_only_between_earliest_and_latest_after_the_reset():
    window = _window()
    assert not window.allows(_pacific(0, 5))      # before the margin after the reset
    assert window.allows(_pacific(0, 15))
    assert window.allows(_pacific(10, 0))         # 600 minutes after the reset
    assert not window.allows(_pacific(10, 5))
    assert not window.allows(_pacific(23, 0))


def test_next_open_is_now_when_allowed_else_the_next_opening():
    window = _window()
    assert window.next_open(_pacific(3, 0)) == _pacific(3, 0).astimezone(timezone.utc)
    assert window.next_open(_pacific(11, 30)) == _pacific(0, 15, day=17).astimezone(timezone.utc)
    assert window.next_open(_pacific(0, 2)) == _pacific(0, 15).astimezone(timezone.utc)


def test_used_up_allowance_closes_the_rest_of_the_day():
    until = int(_pacific(0, 0, day=17).timestamp())
    window = _window(exhausted_until=until)
    assert not window.allows(_pacific(5, 0))                 # inside the hours, but today's allowance is gone
    assert window.allows(_pacific(5, 0, day=17))
    assert window.next_open(_pacific(5, 0)) == _pacific(0, 15, day=17).astimezone(timezone.utc)


@pytest.mark.asyncio
async def test_running_out_pulls_the_window_earlier_and_clean_days_relax_it(se_db):
    rule = allowance.load_rules().rules[0]
    failed_at = int(_pacific(9, 10).timestamp())             # 550 minutes after the reset
    before, after = await allowance.note_used_up(rule, "yt", failed_at)
    assert (before.latest, after.latest) == (600, 490)       # 550 less the 60-minute margin
    assert after.exhausted_until == int(_pacific(0, 0, day=17).timestamp())

    _, later = await allowance.note_used_up(rule, "yt", int(_pacific(11, 0, day=17).timestamp()))
    assert later.latest == 490                                # a later failure never widens the window
    _, floor = await allowance.note_used_up(rule, "yt", int(_pacific(1, 0, day=18).timestamp()))
    assert floor.latest == 180                                # never earlier than the floor

    last = int(_pacific(1, 0, day=18).timestamp())
    assert await allowance.relax_windows(last + 6 * 86400) == []
    changed = await allowance.relax_windows(last + 7 * 86400)
    assert changed[0]["to"] == 210
    assert await allowance.relax_windows(last + 8 * 86400) == []   # one step per clean run
    assert (await allowance.window_for("youtube", "yt")).latest == 210
    assert (await allowance.window_for("youtube", "local:yt")).latest == 600   # another Postiz, another allowance


# ------------------------------------------------------------------ planning

NOW = datetime(2026, 11, 16, 7, 0, tzinfo=timezone.utc)   # Monday 07:00 GMT, an hour before YouTube's reset


def _planner(providers, existing=(), windows=None, **schedule) -> SlotPlanner:
    channels = [{"channel_id": p, "provider": p, "cadence": {}} for p in providers]
    settings = ScheduleSettings(**{"use_best_times": False, **schedule})
    return SlotPlanner(settings, channels, list(existing), now=NOW, rng=random.Random(3),
                       windows=windows or {})


def test_planner_keeps_youtube_inside_its_window():
    window = _window(latest=300)                               # 08:15–13:00 UK
    planner = _planner(["youtube"], windows={"youtube": window}, window_start="08:00", window_end="21:00")
    for _ in range(2):
        when = planner.next_slot(["youtube"])
        planner.reserve(["youtube"], when)
        assert window.allows(when)
        assert when.astimezone(LONDON).hour < 14


def test_other_networks_keep_their_time_when_youtube_cannot_join():
    window = _window(latest=300)
    planner = _planner(["instagram", "youtube"], windows={"youtube": window})
    evening = ScheduleWindow(fixed_time="19:15")
    groups = planner.plan(["instagram", "youtube"], day=NOW.date(), window=evening)
    times = {cid: when for when, cids in groups for cid in cids}
    assert times["instagram"].astimezone(LONDON).strftime("%H:%M") == "19:15"
    assert window.allows(times["youtube"])                     # its own time, same day, inside the allowance
    assert times["youtube"].astimezone(LONDON).date() == NOW.date()


def test_youtube_shares_the_time_when_it_suits():
    planner = _planner(["instagram", "youtube"], windows={"youtube": _window()})
    groups = planner.plan(["instagram", "youtube"], day=NOW.date(), window=ScheduleWindow(fixed_time="10:00"))
    assert len(groups) == 1 and sorted(groups[0][1]) == ["instagram", "youtube"]


# ------------------------------------------------------------- failed posts

async def _channels(store_id: str) -> None:
    for cid, provider in (("yt", "youtube"), ("ig", "instagram"), ("th", "threads"), ("fb", "facebook"), ("x", "x")):
        await config_store.upsert_channel_from_publisher(store_id, {
            "channel_id": cid, "provider": provider, "name": provider.title(),
        })


async def _failed(store_id: str, *, provider: str = "youtube", channel: str = "yt", message: str = QUOTA,
                  error_type: str = "PlatformRejected", ago: int = 600, caption: str = "Hello") -> tuple[str, str]:
    when = int(time.time()) - ago
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "single_product", "product_ids": [], "status": "failed", "scheduled_at": when,
        "options": {"channel_ids": [channel], "channel_times": {channel: when}},
    })
    ids = await post_store.replace_targets(store_id, post_id, [
        {"channel_id": channel, "provider": provider, "caption": caption, "scheduled_at": when},
    ])
    await post_store.update_target(ids[0], status="failed", error_type=error_type, error_message=message,
                                   external_id="ext-1", last_synced_at=when)
    return post_id, ids[0]


async def _publish_jobs(post_id: str) -> list[dict]:
    return [j for j in await job_store.list_jobs(job_type="post.publish", limit=50)
            if j.get("correlation_id") == post_id]


@pytest.mark.asyncio
async def test_used_up_allowance_is_learned_and_the_post_goes_out_after_the_reset(se_db):
    await _channels(se_db)
    post_id, target_id = await _failed(se_db)
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)

    assert outcome["response"] == "wait_for_reset" and outcome["rule"] == "youtube_daily_allowance"
    target = await post_store.get_target(target_id)
    window = await allowance.window_for("youtube", "yt")
    assert target["status"] == "pending" and target["external_id"] == "" and target["error_message"] == ""
    assert target["scheduled_at"] >= window.exhausted_until > time.time()
    assert window.allows(datetime.fromtimestamp(target["scheduled_at"], tz=timezone.utc))
    post = await post_store.get_post(se_db, post_id)
    assert post["status"] == "approved" and post["options"][problems.RETRIES_KEY] == {target_id: 1}
    assert len(await _publish_jobs(post_id)) == 1


@pytest.mark.asyncio
async def test_retries_spread_one_extra_post_a_day(se_db):
    await _channels(se_db)
    await save_settings(se_db, {"schedule": {"posts_per_channel_per_day": 1}})
    days = set()
    for index in range(3):
        _, target_id = await _failed(se_db, ago=600 + index * 60)
        await problems.handle_failed_target(se_db, target_id, allow_ai=False)
        target = await post_store.get_target(target_id)
        window = await allowance.window_for("youtube", "yt")
        days.add(window.last_reset(datetime.fromtimestamp(target["scheduled_at"], tz=timezone.utc)))
    assert len(days) == 3    # one extra post a day: three retries land on three different days


@pytest.mark.asyncio
async def test_retries_are_capped_and_then_a_person_is_asked(se_db):
    await _channels(se_db)
    post_id, target_id = await _failed(se_db)
    for _ in range(2):
        assert (await problems.handle_failed_target(se_db, target_id, allow_ai=False))["response"] == "wait_for_reset"
        await post_store.update_target(target_id, status="failed", error_type="PlatformRejected",
                                       error_message=QUOTA, scheduled_at=int(time.time()) - 60)
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert outcome == {"response": "needs_person", "cause": "YouTube's daily upload allowance ran out",
                       "reason": "retries used up"}
    assert (await post_store.get_target(target_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_a_post_that_may_be_live_is_never_sent_again(se_db):
    await _channels(se_db)
    _, target_id = await _failed(
        se_db, provider="instagram", channel="ig",
        message="Pinterest may have already published this pin, please try again later")
    outcome = await problems.handle_failed_target(se_db, target_id)
    assert outcome["response"] == "needs_person"
    assert (await post_store.get_target(target_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_old_posts_and_deleted_posts_are_left_alone(se_db):
    await _channels(se_db)
    _, old = await _failed(se_db, ago=8 * 86400)
    assert (await problems.handle_failed_target(se_db, old, allow_ai=False))["response"] == "too_old"
    assert (await allowance.window_for("youtube", "yt")).latest <= 600    # still learned from
    _, gone = await _failed(se_db, error_type="MissingInPostiz", message="This post is no longer in Postiz")
    assert (await problems.handle_failed_target(se_db, gone))["response"] == "skipped"


@pytest.mark.asyncio
async def test_unknown_problem_goes_to_the_model_once_and_is_remembered(se_db, monkeypatch):
    from services.social_engine.ai import diagnose

    await _channels(se_db)
    asked: list[str] = []

    async def fake(sctx, **kwargs):
        asked.append(kwargs["message"])
        assert kwargs["min_minutes"] == 15 and kwargs["max_minutes"] == 720
        return diagnose.Diagnosis(response="retry_later", wait_minutes=45, cause="Instagram's servers were busy")

    monkeypatch.setattr(diagnose, "diagnose_failure", fake)
    post_id, target_id = await _failed(se_db, provider="instagram", channel="ig",
                                       message="Media container 1789 not ready (code 9007)")
    assert (await problems.handle_failed_target(se_db, target_id, allow_ai=False)) == {"response": "undecided"}
    assert not asked

    before = int(time.time())
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=True)
    assert outcome["response"] == "retry_later" and outcome["rule"] == "ai"
    target = await post_store.get_target(target_id)
    assert target["status"] == "pending" and target["scheduled_at"] >= before + 45 * 60

    # The same problem with other numbers in it: answered from memory, even without the model.
    _, again = await _failed(se_db, provider="instagram", channel="ig",
                             message="Media container 2222 not ready (code 9007)")
    assert (await problems.handle_failed_target(se_db, again, allow_ai=False))["response"] == "retry_later"
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_model_saying_needs_person_leaves_the_post_failed_and_says_so_once(se_db, monkeypatch):
    from services.social_engine.ai import diagnose

    await _channels(se_db)

    async def fake(sctx, **kwargs):
        return diagnose.Diagnosis(response="needs_person", cause="The title is longer than YouTube allows",
                                  advice="Shorten the title and retry.")

    monkeypatch.setattr(diagnose, "diagnose_failure", fake)
    post_id, target_id = await _failed(se_db, message="invalidTitle")
    for _ in range(2):
        assert (await problems.handle_failed_target(se_db, target_id))["response"] == "needs_person"
    assert (await post_store.get_target(target_id))["status"] == "failed"
    notes = [a for a in await observability.list_activity(store_id=se_db, entity_id=post_id, limit=50)
             if a["stage"] == "problem"]
    assert len(notes) == 1 and "Shorten the title" in notes[0]["message"]


def test_diagnosis_wait_is_cleaned():
    from services.social_engine.ai.diagnose import Diagnosis

    assert Diagnosis(response="retry_later", wait_minutes="90.0", cause="busy").wait_minutes == 90
    assert Diagnosis(response="retry_later", wait_minutes=None, cause="busy").wait_minutes == 0


# ----------------------------------------------------------------- look ahead

class _FakePublisher:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_post(self, external_id: str) -> None:
        self.deleted.append(external_id)

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_scheduled_posts_are_moved_out_of_a_used_up_day(se_db, monkeypatch):
    import services.social_engine.publishers as publishers

    await _channels(se_db)
    fake = _FakePublisher()
    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: fake)
    rule = allowance.load_rules().rules[0]
    now = int(time.time())
    _, window = await allowance.note_used_up(rule, "yt", now)          # today's allowance just ran out

    risky = int((window.next_reset(datetime.fromtimestamp(now, tz=timezone.utc)) - timedelta(minutes=5)).timestamp())
    if risky < now + 30 * 60:      # too close to the reset to matter: nothing to move
        pytest.skip("within half an hour of the allowance reset")
    post_id, _ = await post_store.create_post(se_db, {
        "content_type": "single_product", "product_ids": [], "status": "scheduled", "scheduled_at": risky,
        "options": {"channel_ids": ["yt", "ig"], "channel_times": {"yt": risky, "ig": risky}},
    })
    ids = await post_store.replace_targets(se_db, post_id, [
        {"channel_id": "yt", "provider": "youtube", "caption": "Hello", "scheduled_at": risky},
        {"channel_id": "ig", "provider": "instagram", "caption": "Hello", "scheduled_at": risky},
    ])
    for target_id, external in zip(ids, ("ext-yt", "ext-ig")):
        await post_store.update_target(target_id, status="scheduled", external_id=external)

    result = await problems.protect_scheduled(se_db)
    assert result["moved"] == 1 and fake.deleted == ["ext-yt"]
    youtube, instagram = [await post_store.get_target(i) for i in ids]
    assert youtube["status"] == "pending" and youtube["external_id"] == ""
    assert youtube["scheduled_at"] >= window.exhausted_until
    assert (instagram["status"], instagram["scheduled_at"], instagram["external_id"]) == ("scheduled", risky, "ext-ig")
    post = await post_store.get_post(se_db, post_id)
    assert post["status"] == "scheduled" and problems.RETRIES_KEY not in post["options"]   # a move is not a retry
    assert (await problems.protect_scheduled(se_db))["moved"] == 0


# -------------------------------------------------------------- notifications

@pytest.mark.asyncio
async def test_notifications_are_reported_once_however_their_ids_sort(se_db, monkeypatch):
    import services.social_engine.publishers as publishers
    from services.social_engine.publishers.base import PublisherNotification

    class _Notifier(_FakePublisher):
        async def notifications(self, page: int = 0):
            return [PublisherNotification(external_id="0aaa", created_at=None, content="quota", level="error")]

    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: _Notifier())
    # 2,000 ids already remembered, all sorting after the new one.
    await observability.set_state(f"notifications:seen:{se_db}", [f"z{i:05d}" for i in range(2000)])
    assert (await poll_notifications(se_db))["new"] == 1
    assert (await poll_notifications(se_db))["new"] == 0


# ------------------------------------------------------------------ fixing the post itself

TOO_LONG = ('postiz: posts.create failed with HTTP 400: {"statusCode":400,"provider":"threads",'
            '"name":"shop","message":"post is too long, please fix it"}')
LINK = "https://shop.example/products/red-light?utm_source=threads&utm_medium=social"
LONG_CAPTION = ("Red light at home, the easy way. " * 14).strip() + f"\n\nShop now: {LINK}\n\n#redlight #wellness #glow"


def test_shortening_cuts_the_wording_and_keeps_the_link():
    from services.social_engine.ai import repair
    from services.social_engine.ai.text import measure_for

    measure = measure_for("threads")
    assert measure(LONG_CAPTION) > 500
    shorter = repair.shorten_caption(LONG_CAPTION, repair.shorter_goal(LONG_CAPTION, 500, measure, 10), measure)
    assert measure(shorter) <= 500 and LINK in shorter and "#redlight" in shorter
    assert shorter.startswith("Red light at home")

    # Inside the limit by our count yet refused: go a step under what was sent.
    fits = "A calm evening routine. Ten minutes is enough. Start tonight." + f"\n\n{LINK}"
    goal = repair.shorter_goal(fits, 500, measure, 10)
    assert goal == measure(fits) * 90 // 100
    again = repair.shorten_caption(fits, goal, measure)
    assert measure(again) <= goal and LINK in again

    # No room for wording and hashtags: the hashtags go, the link stays.
    tight = repair.shorten_caption(LONG_CAPTION, 160, measure)
    assert measure(tight) <= 160 and LINK in tight and "#redlight" not in tight


@pytest.mark.asyncio
async def test_too_long_text_is_shortened_and_the_other_channels_go_again_unchanged(se_db):
    await _channels(se_db)
    post_id, threads_id = await _failed(se_db, provider="threads", channel="th", message=TOO_LONG,
                                        error_type="ExternalServiceError", caption=LONG_CAPTION)
    _, facebook_id = await _failed(se_db, provider="facebook", channel="fb", message=TOO_LONG,
                                   error_type="ExternalServiceError", caption=LONG_CAPTION)

    fixed = await problems.handle_failed_target(se_db, threads_id, allow_ai=False)      # no model needed
    assert fixed["response"] == "fix_post" and fixed["rule"] == "text_too_long" and fixed["changed"] == ["caption"]
    target = await post_store.get_target(threads_id)
    assert target["status"] == "pending" and len(target["caption"].encode()) <= 500 and LINK in target["caption"]
    post = await post_store.get_post(se_db, post_id, with_children=False)
    assert post["status"] == "approved" and post["options"][problems.FIXES_KEY] == {threads_id: 1}
    assert len(await _publish_jobs(post_id)) == 1
    note = [a for a in await observability.list_activity(store_id=se_db, entity_id=post_id, limit=20)
            if a["stage"] == "problem"][0]
    assert "Shortened its text" in note["message"] and "automatic fix 1 of 2" in note["message"]

    other = await problems.handle_failed_target(se_db, facebook_id, allow_ai=False)
    assert other["response"] == "retry_later" and other["rule"] == "innocent"
    facebook = await post_store.get_target(facebook_id)
    assert facebook["status"] == "pending" and facebook["caption"] == LONG_CAPTION


@pytest.mark.asyncio
async def test_fixes_are_capped(se_db):
    await _channels(se_db)
    post_id, target_id = await _failed(se_db, provider="threads", channel="th", message=TOO_LONG, caption=LONG_CAPTION)
    for number in (1, 2):
        assert (await problems.handle_failed_target(se_db, target_id))["response"] == "fix_post"
        await post_store.update_target(target_id, status="failed", error_message=TOO_LONG)
    outcome = await problems.handle_failed_target(se_db, target_id)
    assert outcome == {"response": "needs_person", "cause": "Its text was too long for the network",
                       "reason": "fixes used up"}


@pytest.mark.asyncio
async def test_a_refusal_without_a_reason_is_tried_once_more_only(se_db):
    await _channels(se_db)
    message = "The platform rejected this post (no message from Postiz)."
    post_id, target_id = await _failed(se_db, provider="x", channel="x", message=message)
    before = int(time.time())
    first = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert first["response"] == "retry_later" and first["rule"] == "no_reason_given"
    assert first["retry_at"] >= before + 60 * 60
    await post_store.update_target(target_id, status="failed", error_message=message)
    second = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert second["response"] == "needs_person" and second["reason"] == "retries used up"


@pytest.mark.asyncio
async def test_model_can_have_the_text_rewritten_and_a_bad_rewrite_never_goes_out(se_db, monkeypatch):
    from services.social_engine.ai import diagnose, repair
    from services.social_engine.errors import ValidationError

    await _channels(se_db)
    seen: dict = {}

    async def fake_diagnosis(sctx, **kwargs):
        seen.update(kwargs)
        return diagnose.Diagnosis(response="fix_post", cause="Instagram allows at most 30 hashtags",
                                  fix="Remove hashtags until 30 or fewer are left.")

    async def fake_rewrite(sctx, *, target, instruction, **kwargs):
        assert instruction.startswith("Remove hashtags")
        return repair.RepairDraft(caption="Glow at home.\n\n#redlight", title="")

    monkeypatch.setattr(diagnose, "diagnose_failure", fake_diagnosis)
    monkeypatch.setattr(repair, "rewrite_refused", fake_rewrite)
    caption = "Glow at home.\n\n" + " ".join(f"#tag{i}" for i in range(40))
    post_id, target_id = await _failed(se_db, provider="instagram", channel="ig", caption=caption,
                                       message="Too many hashtags (code 2207051)")
    assert (await problems.handle_failed_target(se_db, target_id, allow_ai=False)) == {"response": "undecided"}
    outcome = await problems.handle_failed_target(se_db, target_id)
    assert outcome["response"] == "fix_post" and outcome["rule"] == "ai"
    assert seen["content"]["caption"] == caption and seen["can_fix"] is True
    target = await post_store.get_target(target_id)
    assert target["status"] == "pending" and target["caption"] == "Glow at home.\n\n#redlight"

    async def refused_rewrite(sctx, **kwargs):
        raise ValidationError("the link https://x.example is missing or was changed")

    monkeypatch.setattr(repair, "rewrite_refused", refused_rewrite)
    _, other_id = await _failed(se_db, provider="instagram", channel="ig", caption=caption,
                                message="Too many hashtags (code 2207052)")
    outcome = await problems.handle_failed_target(se_db, other_id)
    assert outcome["response"] == "needs_person" and "passed the checks" in outcome["reason"]
    other = await post_store.get_target(other_id)
    assert other["status"] == "failed" and other["caption"] == caption


def test_a_rewrite_is_checked_before_it_may_go_out():
    from services.social_engine.ai import repair
    from services.social_engine.ai.text import measure_for
    from services.social_engine.models import profile_for

    def problems_of(new: str, old: str = f"Sleep better tonight.\n\n{LINK}") -> list[str]:
        return repair.repair_problems(
            repair.RepairDraft(caption=new), caption=old, title="", channel_id="ig", limit=120,
            profile=profile_for("instagram"), measure=measure_for("instagram"), banned_terms=["miracle"], health=True,
        )

    assert problems_of(f"Sleep well tonight.\n\n{LINK}") == []
    assert any("nothing was changed" in p for p in problems_of(f"Sleep better tonight.\n\n{LINK}"))
    assert any("missing or was changed" in p for p in problems_of("Sleep well tonight."))
    assert any("limit is 120" in p for p in problems_of("Sleep well tonight. " * 10 + LINK))
    assert any("banned term" in p for p in problems_of(f"A miracle for sleep.\n\n{LINK}"))
    assert any("laim" in p for p in problems_of(f"This cures insomnia.\n\n{LINK}"))


def test_diagnosis_only_fixes_when_offered_and_told_what_to_change():
    from services.social_engine.ai import diagnose

    assert diagnose.Diagnosis(response="fix_post", cause="Too many tags", fix=" Remove  five ").fix == "Remove five"


# ------------------------------------------------------------------ HTML tags left in a caption

TAGGED = "<p>A simple addition to your routine. 👣</p><p>Soft &amp; adjustable.</p>\n\nShop Now: https://shop.example/p\n\n#FootCare"


def test_a_writer_answering_in_html_gives_plain_text():
    from services.social_engine.ai.captions import ChannelDraft
    from services.social_engine.ai.text import plain_from_markup

    assert ChannelDraft(caption=TAGGED).caption == (
        "A simple addition to your routine. 👣\n\nSoft & adjustable.\n\nShop Now: https://shop.example/p\n\n#FootCare")
    assert plain_from_markup("Under 5 mins <3 & easy") == "Under 5 mins <3 & easy"      # no tags: untouched
    assert plain_from_markup("One<br>Two<ul><li>a</li><li>b</li></ul>") == "One\nTwo\na\nb"   # list after a line


@pytest.mark.asyncio
async def test_a_ready_made_post_is_never_rewritten_after_a_refusal(se_db):
    """Its text came from outside the engine (pipeline/ready_post.py): it goes out as written or not at all."""
    await _channels(se_db)
    post_id, target_id = await _failed(se_db, provider="x", channel="x", caption=TAGGED,
                                       message="The platform rejected this post (no message from Postiz).")
    await post_store.update_post(se_db, post_id, rule_type="ready", content_type="ready_text")
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert outcome["response"] == "needs_person" and "outside the engine" in outcome["reason"]
    target = await post_store.get_target(target_id)
    assert target["status"] == "failed" and target["caption"] == TAGGED


@pytest.mark.asyncio
async def test_a_post_refused_without_a_reason_is_cleaned_of_tags_instead_of_sent_again_as_it_was(se_db):
    await _channels(se_db)
    post_id, target_id = await _failed(se_db, provider="x", channel="x", caption=TAGGED,
                                       message="The platform rejected this post (no message from Postiz).")
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert outcome["response"] == "fix_post" and outcome["rule"] == "markup" and outcome["changed"] == ["caption"]
    target = await post_store.get_target(target_id)
    assert target["status"] == "pending" and "<p>" not in target["caption"] and "Soft & adjustable." in target["caption"]
    assert "https://shop.example/p" in target["caption"]

    # The allowance rule still wins: a quota refusal is not a text problem.
    _, yt = await _failed(se_db, caption=TAGGED)
    assert (await problems.handle_failed_target(se_db, yt))["response"] == "wait_for_reset"


@pytest.mark.asyncio
async def test_waiting_x_posts_with_tags_are_cleaned_before_they_fail(se_db, monkeypatch):
    from services.social_engine import publishers

    await _channels(se_db)
    when = int(time.time()) + 6 * 3600
    post_id, _ = await post_store.create_post(se_db, {
        "content_type": "single_product", "product_ids": [], "status": "scheduled", "scheduled_at": when,
        "options": {"channel_ids": ["x", "fb"]},
    })
    ids = await post_store.replace_targets(se_db, post_id, [
        {"channel_id": "x", "provider": "x", "caption": TAGGED, "scheduled_at": when},
        {"channel_id": "fb", "provider": "facebook", "caption": TAGGED, "scheduled_at": when},
    ])
    for target_id in ids:
        await post_store.update_target(target_id, status="scheduled", external_id=f"ext-{target_id}")
    deleted = []

    class Publisher:
        async def delete_post(self, external_id):
            deleted.append(external_id)

        async def aclose(self):
            pass

    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: Publisher())
    result = await problems.protect_scheduled(se_db)
    assert result["cleaned"] == 1 and deleted == [f"ext-{ids[0]}"]
    x, fb = await post_store.get_target(ids[0]), await post_store.get_target(ids[1])
    assert x["status"] == "pending" and "<p>" not in x["caption"] and x["scheduled_at"] == when
    assert fb["status"] == "scheduled" and fb["caption"] == TAGGED            # only the networks named in the rules


# ------------------------------------------------- a channel that keeps failing

NO_REASON = "The platform rejected this post (no message from Postiz)."


async def _waiting(store_id: str, channel: str, provider: str, *, status: str, in_hours: int) -> str:
    when = int(time.time()) + in_hours * 3600
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "single_product", "product_ids": [], "status": "scheduled", "scheduled_at": when,
        "options": {"channel_ids": [channel]},
    })
    ids = await post_store.replace_targets(store_id, post_id, [
        {"channel_id": channel, "provider": provider, "caption": "Hi", "scheduled_at": when},
    ])
    await post_store.update_target(ids[0], status=status, external_id=f"ext-{ids[0]}" if status == "scheduled" else "")
    return ids[0]


@pytest.mark.asyncio
async def test_a_channel_that_keeps_failing_is_switched_off_and_its_waiting_posts_withdrawn(se_db, monkeypatch):
    from services.social_engine import publishers

    await _channels(se_db)
    _, published = await _failed(se_db, provider="x", channel="x", ago=9000)
    await post_store.update_target(published, status="published", error_message="")
    deleted = []

    class Publisher:
        async def delete_post(self, external_id):
            deleted.append(external_id)

        async def aclose(self):
            pass

    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: Publisher())
    scheduled = await _waiting(se_db, "x", "x", status="scheduled", in_hours=5)
    pending = await _waiting(se_db, "x", "x", status="pending", in_hours=30)
    other = await _waiting(se_db, "fb", "facebook", status="scheduled", in_hours=5)

    _, first = await _failed(se_db, provider="x", channel="x", message=NO_REASON, ago=8000)
    _, second = await _failed(se_db, provider="x", channel="x", message=NO_REASON, ago=7000)
    assert (await problems.handle_failed_target(se_db, second, allow_ai=False))["response"] == "retry_later"
    assert (await config_store.get_channel(se_db, "x"))["enabled"]          # two in a row: not yet
    await post_store.update_target(second, status="failed", error_message=NO_REASON)   # its retry failed too

    _, third = await _failed(se_db, provider="x", channel="x", message=NO_REASON, ago=6000)
    outcome = await problems.handle_failed_target(se_db, third, allow_ai=False)
    assert outcome["response"] == "channel_paused" and outcome["failures"] == 3 and outcome["withdrawn"] == 2
    assert not (await config_store.get_channel(se_db, "x"))["enabled"]
    assert deleted == [f"ext-{scheduled}"]
    for target_id in (scheduled, pending):
        target = await post_store.get_target(target_id)
        assert target["status"] == "cancelled" and target["error_type"] == "ChannelPaused"
    assert (await post_store.get_target(third))["status"] == "failed"          # not sent again
    assert (await post_store.get_target(other))["status"] == "scheduled"      # other channels untouched

    # Switched back on by the owner: the old failures no longer count.
    await config_store.update_channel_preferences(se_db, "x", enabled=True)
    _, fresh = await _failed(se_db, provider="x", channel="x", message=NO_REASON, ago=-60)
    assert (await problems.handle_failed_target(se_db, fresh, allow_ai=False))["response"] == "retry_later"
    assert (await config_store.get_channel(se_db, "x"))["enabled"]


@pytest.mark.asyncio
async def test_failures_that_are_not_the_channels_fault_never_switch_it_off(se_db):
    await _channels(se_db)
    blamed = 'postiz: posts.create failed with HTTP 400: {"statusCode":400,"provider":"instagram"}'
    for ago in (9000, 8000, 7000):
        await _failed(se_db, provider="x", channel="x", message=blamed, ago=ago)     # Postiz blamed another network
    _, own = await _failed(se_db, provider="x", channel="x", message=NO_REASON, ago=6000)
    assert (await problems.handle_failed_target(se_db, own, allow_ai=False))["response"] == "retry_later"
    for ago in (9000, 8000, 7000):
        await _failed(se_db, ago=ago)                                               # YouTube's daily allowance
    _, quota = await _failed(se_db, ago=6000)
    assert (await problems.handle_failed_target(se_db, quota, allow_ai=False))["response"] == "wait_for_reset"
    assert (await config_store.get_channel(se_db, "x"))["enabled"]
    assert (await config_store.get_channel(se_db, "yt"))["enabled"]


# ------------------------------------------- a ready-made post keeps its day

def _london(day, hour: int) -> int:
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=LONDON).timestamp())


def _london_day(ts: int):
    return datetime.fromtimestamp(int(ts), LONDON).date()


async def _ready(store_id: str, post_id: str, day) -> None:
    """Make the post a ready-made one (pipeline/ready_post.py) made for `day`."""
    post = await post_store.get_post(store_id, post_id, with_children=False)
    await post_store.update_post(store_id, post_id, rule_type="ready", content_type="ready_text",
                                 options={**post["options"], "ready_day": day.isoformat()})


async def _youtube_post(store_id: str, when: int, *, status: str, external_id: str = "") -> tuple[str, str]:
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "single_product", "product_ids": [], "status": status, "scheduled_at": when,
        "options": {"channel_ids": ["yt"], "channel_times": {"yt": when}},
    })
    [target_id] = await post_store.replace_targets(store_id, post_id, [
        {"channel_id": "yt", "provider": "youtube", "caption": "Hello", "scheduled_at": when},
    ])
    if external_id:
        await post_store.update_target(target_id, status="scheduled", external_id=external_id)
    return post_id, target_id


@pytest.mark.asyncio
async def test_a_failed_ready_made_post_is_never_sent_again_on_another_day(se_db, tmp_path, monkeypatch):
    path = tmp_path / "rules_with_next_day.json"
    path.write_text(json.dumps({**RULES, "rules": [*RULES["rules"], {
        "key": "come_back_tomorrow", "label": "The network asked for a day's wait", "providers": [],
        "match": ["come back tomorrow"], "response": "retry_next_day"}]}))
    monkeypatch.setenv(allowance.RULES_FILE_ENV, str(path))
    await _channels(se_db)
    await save_settings(se_db, {"schedule": {"timezone": "Europe/London"}})
    today = datetime.now(LONDON).date()

    _, ordinary = await _failed(se_db, provider="instagram", channel="ig", message="please come back tomorrow")
    assert (await problems.handle_failed_target(se_db, ordinary, allow_ai=False))["response"] == "retry_next_day"
    moved = await post_store.get_target(ordinary)                  # an ordinary post goes again the next day
    assert moved["status"] == "pending" and _london_day(moved["scheduled_at"]) > today

    post_id, target_id = await _failed(se_db, provider="facebook", channel="fb", message="please come back tomorrow")
    before = await post_store.get_target(target_id)
    await _ready(se_db, post_id, _london_day(before["scheduled_at"]))
    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert outcome["response"] == "needs_person" and outcome["reason"] == "no time left on its day"
    kept = await post_store.get_target(target_id)
    assert (kept["status"], kept["scheduled_at"]) == ("failed", before["scheduled_at"])
    assert (await post_store.get_post(se_db, post_id))["status"] == "failed"
    assert await _publish_jobs(post_id) == []


@pytest.mark.asyncio
async def test_a_failed_ready_made_post_goes_again_on_its_own_day(se_db):
    """Made for the day after tomorrow and refused when it was sent for scheduling: it goes again on that day,
    not an hour from now."""
    await _channels(se_db)
    await save_settings(se_db, {"schedule": {"timezone": "Europe/London"}})
    its_day = (datetime.now(LONDON) + timedelta(days=2)).date()
    post_id, target_id = await _failed(se_db, provider="facebook", channel="fb", message="Please try again later")
    await post_store.update_target(target_id, scheduled_at=_london(its_day, 14))
    await _ready(se_db, post_id, its_day)

    outcome = await problems.handle_failed_target(se_db, target_id, allow_ai=False)
    assert outcome["response"] == "retry_later"
    target = await post_store.get_target(target_id)
    assert target["status"] == "pending" and _london_day(target["scheduled_at"]) == its_day
    assert len(await _publish_jobs(post_id)) == 1


@pytest.mark.asyncio
async def test_a_scheduled_ready_made_post_is_never_moved_to_another_day(se_db, monkeypatch):
    import services.social_engine.publishers as publishers

    await _channels(se_db)
    # The brand posts in the evening only, after YouTube's safe hours (until about 18:00 UK): no safe time the same day.
    await save_settings(se_db, {"schedule": {"timezone": "Europe/London", "window_start": "19:00", "window_end": "21:00"}})
    fake = _FakePublisher()
    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: fake)
    tomorrow = (datetime.now(LONDON) + timedelta(days=1)).date()
    risky = _london(tomorrow, 20)
    _, ordinary = await _youtube_post(se_db, risky, status="scheduled", external_id="ext-ordinary")
    ready_post, ready = await _youtube_post(se_db, risky, status="scheduled", external_id="ext-ready")
    await _ready(se_db, ready_post, tomorrow)

    result = await problems.protect_scheduled(se_db)
    assert result["moved"] == 1 and fake.deleted == ["ext-ordinary"]
    moved = await post_store.get_target(ordinary)                  # an ordinary post waits for the next safe hours
    assert moved["status"] == "pending" and _london_day(moved["scheduled_at"]) > tomorrow
    kept = await post_store.get_target(ready)
    assert (kept["status"], kept["scheduled_at"], kept["external_id"]) == ("scheduled", risky, "ext-ready")


@pytest.mark.asyncio
async def test_a_scheduled_ready_made_post_moves_to_a_safe_time_on_its_own_day(se_db, monkeypatch):
    import services.social_engine.publishers as publishers

    await _channels(se_db)
    # The brand's own post of the day is taken: its planner has no room tomorrow, but a ready-made post comes on top.
    await save_settings(se_db, {"schedule": {"timezone": "Europe/London", "posts_per_channel_per_day": 1}})
    fake = _FakePublisher()
    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: fake)
    tomorrow = (datetime.now(LONDON) + timedelta(days=1)).date()
    await _youtube_post(se_db, _london(tomorrow, 10), status="approved")
    ready_post, ready = await _youtube_post(se_db, _london(tomorrow, 20), status="scheduled", external_id="ext-ready")
    await _ready(se_db, ready_post, tomorrow)

    assert (await problems.protect_scheduled(se_db))["moved"] == 1 and fake.deleted == ["ext-ready"]
    target = await post_store.get_target(ready)
    assert target["status"] == "pending" and _london_day(target["scheduled_at"]) == tomorrow
    window = await allowance.window_for("youtube", "yt")
    assert window.allows(datetime.fromtimestamp(target["scheduled_at"], tz=timezone.utc))


@pytest.mark.asyncio
async def test_publishing_never_moves_a_ready_made_post_into_another_day(se_db, monkeypatch):
    import services.social_engine.publishers as publishers
    from services.social_engine.pipeline.publish import publish_post
    from services.social_engine.publishers.base import PublishedTarget

    class _Sends(_FakePublisher):
        async def create_posts(self, request):
            return [PublishedTarget(target_id=t.target_id, channel_id=t.channel_id, external_id=f"ext-{t.target_id}")
                    for t in request.targets]

    monkeypatch.setattr(publishers, "get_publisher", lambda *a, **k: _Sends())
    await _channels(se_db)
    await save_settings(se_db, {"schedule": {"timezone": "Europe/London"}})
    tomorrow = (datetime.now(LONDON) + timedelta(days=1)).date()
    evening = _london(tomorrow, 20)        # after YouTube's safe hours: the next opening is the morning after
    night = _london(tomorrow, 3)           # before they open: the next opening is the same morning

    ordinary_post, ordinary = await _youtube_post(se_db, evening, status="approved")
    assert (await publish_post(se_db, ordinary_post))["created"] == 1
    assert _london_day((await post_store.get_target(ordinary))["scheduled_at"]) > tomorrow   # as it always was

    late_post, late = await _youtube_post(se_db, evening, status="approved")
    await _ready(se_db, late_post, tomorrow)
    assert await publish_post(se_db, late_post) == {"status": "failed", "created": 0}
    target = await post_store.get_target(late)
    assert (target["status"], target["error_type"], target["scheduled_at"]) == ("failed", "Expired", evening)
    assert (await post_store.get_post(se_db, late_post))["status"] == "failed"

    early_post, early = await _youtube_post(se_db, night, status="approved")
    await _ready(se_db, early_post, tomorrow)
    assert (await publish_post(se_db, early_post))["created"] == 1
    target = await post_store.get_target(early)
    assert target["status"] == "scheduled" and _london_day(target["scheduled_at"]) == tomorrow
    assert (await allowance.window_for("youtube", "yt")).allows(datetime.fromtimestamp(target["scheduled_at"], tz=timezone.utc))
