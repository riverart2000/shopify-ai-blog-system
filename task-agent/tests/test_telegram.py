"""Telegram bot: only Joe gets in, cards and buttons work, and nothing changes without Confirm."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
import respx
from pydantic import SecretStr
from pydantic_ai import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from task_agent.social import SocialError
from task_agent.telegram.bot import TelegramBot

TOKEN = "123:secret-token"
TG = f"https://api.telegram.org/bot{TOKEN}"
SE = "http://social.test/api/social-engine"
JOE = {"id": 42, "username": "JoeBains"}
PRIVATE = {"id": 4242, "type": "private"}

POST = {
    "id": "post_1",
    "title": "Massage gun",
    "status": "pending_approval",
    "scheduled_at": 1793700000,
    "base_caption": "Thirty speeds for your routine.",
    "preview_asset_id": "media_1",
    "targets": [{"provider": "instagram"}, {"provider": "facebook"}],
    "review": {"ai_review": {"score": 5, "issues": ["Caption repeats the title"]}},
}


@pytest.fixture
def bot(settings, store):
    settings = settings.model_copy(
        update={
            "telegram_bot_token": SecretStr(TOKEN),
            "telegram_owner_username": "JoeBains",
            "social_api_url": SE,
            "social_api_key": SecretStr("se-key"),
        }
    )
    return TelegramBot(store, settings)


@pytest.fixture
def tg():
    """Fake Telegram: records every call, returns a message id."""
    with respx.mock(assert_all_called=False) as mock:
        calls: list[tuple[str, dict]] = []

        def record(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            if request.headers.get("content-type", "").startswith("application/json"):
                body = json.loads(request.content or b"{}")
            else:
                body = {"multipart": True}
            calls.append((method, body))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(calls), "username": "joe_bot"}})

        mock.route(url__startswith=TG).mock(side_effect=record)
        mock.calls_made = calls  # type: ignore[attr-defined]
        yield mock


def sent(mock, method: str) -> list[dict]:
    return [body for name, body in mock.calls_made if name == method]


def message(text: str, user=JOE, chat=PRIVATE) -> dict:
    return {"update_id": 1, "message": {"from": user, "chat": chat, "text": text}}


def button(data: str, *, photo: bool = False) -> dict:
    msg = {"message_id": 7, "chat": PRIVATE, "caption" if photo else "text": "card"}
    if photo:
        msg["photo"] = [{"file_id": "x"}]
    return {"update_id": 2, "callback_query": {"id": "cb1", "from": JOE, "data": data, "message": msg}}


async def link(bot) -> None:
    await bot.handle_update(bot.api(), message("/start"))


async def test_only_joe_gets_in_and_is_locked_to_his_id(bot, tg):
    api = bot.api()
    await bot.handle_update(api, message("hi", user={"id": 7, "username": "someone"}))
    assert not tg.calls_made and bot.tg.owner() == (None, None)
    await bot.handle_update(api, message("hi", chat={"id": 1, "type": "group"}))  # groups never count
    assert bot.tg.owner() == (None, None)

    await link(bot)
    assert bot.tg.owner() == (42, 4242) and "Connected" in sent(tg, "sendMessage")[0]["text"]
    # Same username, different account (e.g. a renamed handle) is refused after linking.
    assert not bot.authorised({"id": 99, "username": "JoeBains"}, PRIVATE)
    assert bot.authorised(JOE, PRIVATE)


async def test_post_card_sent_once_then_closed_when_decided_elsewhere(bot, tg):
    await link(bot)
    tg.get(f"{SE}/posts").mock(
        side_effect=[
            httpx.Response(200, json={"posts": [POST], "counts": {}}),
            httpx.Response(200, json={"posts": [POST], "counts": {}}),
            httpx.Response(200, json={"posts": [], "counts": {}}),
        ]
    )
    tg.get(f"{SE}/media/media_1").mock(
        return_value=httpx.Response(200, content=b"jpeg", headers={"content-type": "image/jpeg"})
    )
    tg.get(f"{SE}/posts/post_1").mock(return_value=httpx.Response(200, json={"post": {**POST, "status": "approved"}}))
    api = bot.api()
    assert await bot.notifier.post_cards(api, 4242) == 1
    assert len(sent(tg, "sendPhoto")) == 1
    assert await bot.notifier.post_cards(api, 4242) == 0  # not sent twice
    await bot.notifier.post_cards(api, 4242)  # approved in the admin app meanwhile
    assert "Approved" in sent(tg, "editMessageCaption")[0]["caption"]


async def test_approve_button_approves_the_post(bot, tg):
    await link(bot)
    approve = tg.post(f"{SE}/posts/post_1/approve").mock(return_value=httpx.Response(200, json={"ok": True}))
    await bot.handle_update(bot.api(), button("post:post_1:a", photo=True))
    assert approve.call_count == 1
    assert "Approved" in sent(tg, "editMessageCaption")[0]["caption"]


def proposer(campaign_tool_args: dict):
    def model(messages, info: AgentInfo) -> ModelResponse:
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("propose_pause_campaign", campaign_tool_args)])
        return ModelResponse(parts=[TextPart("I've proposed pausing Halloween 2026.")])

    return FunctionModel(model)


async def test_instructions_need_confirm_and_run_once(bot, tg):
    await link(bot)
    tg.get(f"{SE}/campaigns").mock(
        return_value=httpx.Response(
            200, json={"campaigns": [{"id": "cmp_1", "name": "Halloween 2026", "status": "active"}]}
        )
    )
    pause = tg.post(f"{SE}/campaigns/cmp_1/status").mock(return_value=httpx.Response(200, json={"ok": True}))
    bot.model = proposer({"campaign_id": "cmp_1"})

    await bot.reply(bot.api(), 4242, "pause the halloween campaign")
    assert pause.call_count == 0  # proposing changes nothing
    confirm = sent(tg, "sendMessage")[-1]
    assert confirm["text"] == "Confirm? Pause “Halloween 2026”"
    data = confirm["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    await bot.handle_update(bot.api(), button(data))
    assert pause.call_count == 1 and json.loads(pause.calls[0].request.content) == {"status": "paused"}
    await bot.handle_update(bot.api(), button(data))  # pressing again does nothing
    assert pause.call_count == 1
    assert sent(tg, "answerCallbackQuery")[-1]["text"] == "Already handled."


async def test_cancel_runs_nothing(bot, tg):
    await link(bot)
    tg.get(f"{SE}/campaigns").mock(
        return_value=httpx.Response(200, json={"campaigns": [{"id": "cmp_1", "name": "Halloween 2026"}]})
    )
    pause = tg.post(f"{SE}/campaigns/cmp_1/status").mock(return_value=httpx.Response(200, json={"ok": True}))
    bot.model = proposer({"campaign_id": "cmp_1"})
    await bot.reply(bot.api(), 4242, "pause it")
    data = sent(tg, "sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    await bot.handle_update(bot.api(), button(data))
    assert pause.call_count == 0 and "Cancelled" in sent(tg, "editMessageText")[-1]["text"]


async def test_failed_task_is_reported_once_with_a_retry_button(bot, tg, store):
    await link(bot)
    api = bot.api()
    await bot.notifier.task_updates(api, 4242)  # first run only sets the starting point
    job_id, _ = store.enqueue("research", "Find venues", {"question": "where?"}, [])
    store.claim_next()
    store.fail(job_id, "Gave up after 3 attempts")
    await bot.notifier.task_updates(api, 4242)
    await bot.notifier.task_updates(api, 4242)
    failures = [m for m in sent(tg, "sendMessage") if "failed" in m["text"]]
    assert len(failures) == 1 and failures[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == (
        f"task:{job_id}:retry"
    )


async def test_event_sync_reports_only_pages_with_a_problem_and_can_run_again(bot, tg, store):
    await link(bot)
    api = bot.api()
    await bot.notifier.task_updates(api, 4242)
    luma = {"site": "Luma", "status": "in_sync", "added": [], "note": ""}
    meetup = {"site": "Meetup", "status": "needs_login", "added": [], "note": "31 Jan is missing."}
    ids = []
    for sites in ([luma], [luma, meetup]):
        job_id, _ = store.enqueue(
            "sync_events", "Sync my events", {"brief": "Sync my shows"}, [],
            template_key="sync-events", template_values={},
        )  # fmt: skip
        store.claim_next()
        store.finish(job_id, {"sites": sites})
        await bot.notifier.task_updates(api, 4242)
        await bot.notifier.task_updates(api, 4242)
        ids.append(job_id)
    (alert,) = [m for m in sent(tg, "sendMessage") if "Sync my events" in m["text"]]
    assert "Meetup: log in" in alert["text"] and "31 Jan is missing" in alert["text"] and "Luma" not in alert["text"]
    assert alert["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"task:{ids[1]}:retry"
    from task_agent.telegram.actions import execute

    text = await execute(bot.ctx, "retry_task", {"job_id": ids[1]})
    assert f"task {ids[1] + 1}" in text and store.require(ids[1]).status == "done"  # the old result stays


async def test_morning_summary_once_a_day(bot, tg, monkeypatch):
    await link(bot)

    async def summary():
        return "☀️ Good morning"

    monkeypatch.setattr(bot.notifier, "summary", summary)
    monkeypatch.setattr(bot.ctx.settings, "telegram_summary_hour", 0)
    api = bot.api()
    assert await bot.notifier.morning(api, 4242) is True
    assert await bot.notifier.morning(api, 4242) is False


async def test_ad_shortlist_goes_out_once_a_week_and_never_repeats_a_video(bot, tg, monkeypatch):
    await link(bot)
    monkeypatch.setattr(bot.ctx.settings, "telegram_summary_hour", 0)
    monkeypatch.setattr(bot.ctx.settings, "telegram_ads_weekday", datetime.now(bot.ctx.tz).weekday())

    def pick(n):
        return {
            "post_id": f"post_{n}",
            "title": f"Video {n}",
            "watched": 100 - n,
            "video_asset_id": f"media_v{n}",
            "text": "Long day at a desk.",
            "post_url": "",
            "link": f"https://bioluxelab.com/products/p{n}?utm_medium=paid",
        }

    tg.get(f"{SE}/analytics/ad-candidates").mock(
        return_value=httpx.Response(200, json={"size": 2, "candidates": [pick(1), pick(2), pick(3)]})
    )
    media = tg.get(url__startswith=f"{SE}/media/media_v").mock(
        return_value=httpx.Response(200, content=b"mp4", headers={"content-type": "video/mp4"})
    )
    api = bot.api()
    assert await bot.notifier.ad_shortlist(api, 4242) is True
    assert len(sent(tg, "sendVideo")) == 2 and bot.tg.sent("ad", "post_2") and not bot.tg.sent("ad", "post_3")
    assert await bot.notifier.ad_shortlist(api, 4242) is False  # once a week

    media.mock(return_value=httpx.Response(404, json={"detail": "Media not found."}))
    await bot.handle_update(api, message("/ads"))  # asked for now: the next one, as text when the file is gone
    text = sent(tg, "sendMessage")[-1]["text"]
    assert text.startswith("🎯 Ad 1 of 1: Video 3") and "products/p3?utm_medium=paid" in text
    assert len(sent(tg, "sendVideo")) == 2


async def test_ad_shortlist_says_where_each_product_is_sold(bot, tg, monkeypatch):
    await link(bot)
    pick = {
        "post_id": "p_us",
        "title": "Bracelet",
        "watched": 50,
        "video_asset_id": "media_v1",
        "text": "Calm.",
        "post_url": "",
        "link": "https://bioluxelab.com/products/b",
        "sold_in": "US only",
    }
    tg.get(f"{SE}/analytics/ad-candidates").mock(
        return_value=httpx.Response(
            200, json={"size": 2, "candidates": [pick, {**pick, "post_id": "p_any", "title": "Mat", "sold_in": ""}]}
        )
    )
    tg.get(url__startswith=f"{SE}/media/").mock(return_value=httpx.Response(404, json={"detail": "gone"}))
    assert await bot.notifier.ad_shortlist(bot.api(), 4242, force=True) is True
    texts = [m["text"] for m in sent(tg, "sendMessage")]
    bracelet = next(t for t in texts if "Bracelet" in t)
    mat = next(t for t in texts if ": Mat" in t)
    assert "Sold in: US only" in bracelet and "Sold in" not in mat


async def test_weekly_review_goes_out_once_and_only_the_autopilots_action_gets_confirm(bot, tg, monkeypatch):
    await link(bot)
    monkeypatch.setattr(bot.ctx.settings, "telegram_summary_hour", 0)
    monkeypatch.setattr(bot.ctx.settings, "telegram_ads_weekday", datetime.now(bot.ctx.tz).weekday())
    review = tg.get(f"{SE}/analytics/weekly-review")
    tg.get(f"{SE}/mentions/visits").mock(return_value=httpx.Response(200, json={"rows": []}))  # quiet week
    review.mock(return_value=httpx.Response(503, json={"detail": "Shopify is down"}))
    api = bot.api()
    with pytest.raises(SocialError):
        await bot.notifier.weekly_review(api, 4242)
    assert await bot.notifier.weekly_review(api, 4242) is False  # not asked again on every tick
    assert review.call_count == 1

    bot.tg.set("review_tried", 0)
    review.mock(
        return_value=httpx.Response(
            200,
            json={
                "text": "📊 Your week",
                "actions": [
                    {"id": "W49:checkout", "kind": "checkout", "executable": False, "text": "Check the checkout."},
                    {"id": "W49:focus", "kind": "focus_products", "executable": True, "text": "Feature “Bowl”."},
                ],
            },
        )
    )
    apply = tg.post(f"{SE}/analytics/weekly-review/apply").mock(
        return_value=httpx.Response(200, json={"ok": True, "message": "Posts will feature “Bowl”."})
    )
    assert await bot.notifier.weekly_review(api, 4242) is True
    assert await bot.notifier.weekly_review(api, 4242) is False  # once a week
    messages = sent(tg, "sendMessage")
    assert messages[-2]["text"] == "📊 Your week"
    assert messages[-1]["text"] == "Confirm? Feature “Bowl”."  # the checkout is Joe's to do: no button
    data = messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    await bot.handle_update(api, button(data))
    assert json.loads(apply.calls[0].request.content) == {"action_id": "W49:focus"}
    assert sent(tg, "answerCallbackQuery")[-1]["text"] == "✅ Done. Posts will feature “Bowl”."
    await bot.handle_update(api, button(data))
    assert apply.call_count == 1


async def test_errors_never_leak_the_token(bot):
    from task_agent.telegram.client import TelegramAPI, TelegramError

    with respx.mock() as mock:
        mock.route(url__startswith=TG).mock(side_effect=httpx.ConnectError("boom"))
        with pytest.raises(TelegramError) as caught:
            await TelegramAPI(TOKEN).get_me()
    assert TOKEN not in str(caught.value) and "secret" not in str(caught.value)


async def test_place_that_needs_joe_gets_one_card_and_done_requeues_it(bot, tg, store):
    from task_agent.promotion import PromotionStore

    await link(bot)
    promotion, _ = store.enqueue("promote_event", "Promote: Breathwork", {}, [])
    store.claim_next()
    store.finish(promotion, {"event": {"title": "Breathwork"}, "places": [], "notes": ""})
    child, _ = store.enqueue("promote_post", "Breathwork → Meetup", {}, [], parent_id=promotion)
    ps = PromotionStore(store)
    target = ps.add(promotion, kind="listing", name="Meetup", url="https://www.meetup.com/")
    ps.update(target, status="needs_you", job_id=child, need_reason="Enter the code Meetup emailed you")

    api = bot.api()
    await bot.notifier.need_cards(api, 4242)
    await bot.notifier.need_cards(api, 4242)
    cards = [m for m in sent(tg, "sendMessage") if "needs you" in m["text"]]
    assert len(cards) == 1 and "Enter the code" in cards[0]["text"]
    done = cards[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert done == f"need:{target}:d"

    await bot.handle_update(api, button(done))
    assert ps.get(target)["status"] == "queued"
    assert "back in the queue" in sent(tg, "editMessageText")[-1]["text"]


async def test_promotion_plan_and_final_report_are_sent_once(bot, tg, store):
    from task_agent.promotion import PromotionStore

    await link(bot)
    api = bot.api()
    await bot.notifier.task_updates(api, 4242)  # sets the starting point
    promotion, _ = store.enqueue("promote_event", "Promote: Breathwork", {}, [])
    store.claim_next()
    store.finish(promotion, {"event": {"title": "Breathwork"}, "places": [], "notes": ""})
    ps = PromotionStore(store)
    meetup = ps.add(promotion, kind="listing", name="Meetup", url="https://www.meetup.com/", status="queued")

    await bot.notifier.task_updates(api, 4242)  # no generic "done" message for a promotion
    await bot.notifier.promotion_updates(api, 4242)
    await bot.notifier.promotion_updates(api, 4242)
    texts = [m["text"] for m in sent(tg, "sendMessage")]
    assert sum("1 place(s) planned" in t for t in texts) == 1 and not any("finished" in t for t in texts)

    ps.update(meetup, status="posted", result_url="https://www.meetup.com/x/events/1")
    await bot.notifier.promotion_updates(api, 4242)
    await bot.notifier.promotion_updates(api, 4242)
    reports = [m["text"] for m in sent(tg, "sendMessage") if "finished" in m["text"]]
    assert len(reports) == 1 and "Live in 1 of 1" in reports[0] and "events/1" in reports[0]


TASK_TOKEN = "456:task-token"
TASK_TG = f"https://api.telegram.org/bot{TASK_TOKEN}"


async def test_task_bot_takes_the_conversation_and_task_messages_once_joe_starts_it(bot, tg, store):
    """Two bots, one owner: once Joe has messaged the task bot, task results and chat go there; posts stay."""
    await link(bot)  # Joe linked the shop bot long ago
    settings = bot.ctx.settings.model_copy(update={"telegram_task_bot_token": SecretStr(TASK_TOKEN)})
    bot.tg.settings = settings  # both bots run with the same settings
    task_bot = TelegramBot(store, settings, bot="task")
    task_calls: list[tuple[str, dict]] = []
    tg.route(url__startswith=TASK_TG).mock(
        side_effect=lambda r: (
            task_calls.append((r.url.path.rsplit("/", 1)[-1], json.loads(r.content or b"{}"))),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 900 + len(task_calls)}}),
        )[1]
    )
    await bot.notifier.task_updates(bot.api(), 4242)  # first run only sets the starting point

    # Before Joe starts the task bot it can't message him, so the shop bot keeps everything.
    assert bot.tg.task_bot() is None
    await task_bot.notifier.tick(task_bot.api())
    assert task_calls == []

    # Strangers are ignored; Joe's /start connects it (same owner, no new link) and sends its help.
    await task_bot.handle_update(task_bot.api(), message("/start", user={"id": 7, "username": "x"}))
    assert task_calls == []
    await task_bot.handle_update(task_bot.api(), message("/start"))
    assert "task agent" in task_calls[-1][1]["text"] and bot.tg.owner() == (42, 4242)
    bot.tg.set("bot_username", "joe_bot")
    task_bot.tg.set("bot_username", "joebains_task_bot")
    assert bot.tg.task_bot() == "joebains_task_bot" and bot.tg.get("bot_username") == "joe_bot"  # kept apart

    # A failed task is reported once, by the task bot only.
    job_id, _ = store.enqueue("research", "Find venues", {"question": "where?"}, [])
    store.claim_next()
    store.fail(job_id, "Gave up after 3 attempts")
    shop_before = len(sent(tg, "sendMessage"))
    await bot.notifier.tick(bot.api())
    await task_bot.notifier.tick(task_bot.api())
    await task_bot.notifier.tick(task_bot.api())
    assert [m for _, m in task_calls if "failed" in m.get("text", "")] != []
    assert len([m for _, m in task_calls if "failed" in m.get("text", "")]) == 1
    assert not [m for m in sent(tg, "sendMessage")[shop_before:] if "failed" in m["text"]]

    # Chatting in the shop bot points to the task bot; its commands still work there.
    await bot.handle_update(bot.api(), message("what's posting tomorrow?"))
    assert "@joebains_task_bot" in sent(tg, "sendMessage")[-1]["text"]
