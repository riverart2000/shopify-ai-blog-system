"""Pitch cards on Telegram: Send / Skip / Done, edit by reply, reply notes and the weekly line."""

from __future__ import annotations

import json
import smtplib
from typing import Any

import httpx
import pytest
import respx
from mention_config import write_config
from pydantic import SecretStr

from task_agent import mentions
from task_agent.mentions import MentionStore, load_config
from task_agent.telegram.bot import TelegramBot

TOKEN = "123:secret-token"
TG = f"https://api.telegram.org/bot{TOKEN}"
SE = "http://social.test/api/social-engine"
JOE = {"id": 42, "username": "JoeBains"}
PRIVATE = {"id": 4242, "type": "private"}
CATALOGUE = [
    {"product_id": "1", "title": "Red Light Panel", "url": "https://bioluxelab.com/products/panel", "type": "Light",
     "tags": [], "summary": "A panel", "prices": {"GBP": 29.99, "USD": 39.0}},
]  # fmt: skip


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path))
    monkeypatch.setattr(mentions, "load_config", lambda path=None: cfg)
    return cfg


@pytest.fixture
def bot(settings, store, config):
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
def notebook(store, config) -> MentionStore:
    return MentionStore(store, config)


class FakeMailbox:
    """Records what would be sent; `error` makes the next send fail."""

    sent: list[dict[str, Any]] = []
    error: Exception | None = None

    def __init__(self, config) -> None:
        self.config = config

    async def send(self, to: str, subject: str, body: str, *, in_reply_to: str = "") -> str:
        if FakeMailbox.error is not None:
            raise FakeMailbox.error
        FakeMailbox.sent.append({"to": to, "subject": subject, "body": body, "in_reply_to": in_reply_to})
        return f"<m{len(FakeMailbox.sent)}@bioluxelab.com>"


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    FakeMailbox.sent, FakeMailbox.error = [], None
    monkeypatch.setattr(mentions, "Mailbox", FakeMailbox)
    return FakeMailbox


@pytest.fixture
def tg():
    """Fake Telegram (records every call) and a fake Social Engine."""
    with respx.mock(assert_all_called=False) as mock:
        calls: list[tuple[str, dict]] = []

        def record(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append((method, json.loads(request.content or b"{}")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 100 + len(calls)}})

        mock.route(url__startswith=TG).mock(side_effect=record)
        mock.get(f"{SE}/mentions/catalogue").mock(return_value=httpx.Response(200, json={"products": CATALOGUE}))

        def check(request: httpx.Request) -> httpx.Response:
            issues = ["health claim: cure"] if "cure" in json.loads(request.content)["text"].lower() else []
            return httpx.Response(200, json={"ok": not issues, "issues": issues})

        mock.post(f"{SE}/mentions/check-text").mock(side_effect=check)
        mock.post(f"{SE}/mentions/backlink").mock(return_value=httpx.Response(200, json={"id": "bl1"}))
        mock.calls_made = calls  # type: ignore[attr-defined]
        yield mock


def sent(mock, method: str) -> list[dict]:
    return [body for name, body in mock.calls_made if name == method]


def button(data: str, message_id: int = 101) -> dict:
    msg = {"message_id": message_id, "chat": PRIVATE, "text": "card"}
    return {"update_id": 2, "callback_query": {"id": "cb1", "from": JOE, "data": data, "message": msg}}


def reply_to(message_id: int, text: str) -> dict:
    msg = {"from": JOE, "chat": PRIVATE, "text": text, "reply_to_message": {"message_id": message_id}}
    return {"update_id": 3, "message": msg}


async def link(bot) -> None:
    bot.tg.link_owner(42, 4242, "JoeBains")


def add(notebook: MentionStore, **over: Any) -> int:
    pitch = {
        "source": "request", "request_key": "haro:1", "place_name": "Mag", "place_url": "https://mag.co.uk/",
        "domain": "mag.co.uk", "contact_email": "jo@mag.co.uk", "answer_url": "", "market": "GB",
        "products": [{"id": "1", "title": "Red Light Panel", "url": "https://bioluxelab.com/products/panel"}],
        "subject": "Sleep gadgets", "draft": "Hi Jo, our Red Light Panel is £29.99.", "why": "asked", **over,
    }  # fmt: skip
    return notebook.add_pitch(1, pitch)


def card_buttons(message: dict) -> list[str]:
    return [b["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for b in row]


async def test_card_sent_once_with_send_and_skip(bot, tg, notebook):
    await link(bot)
    pitch_id = add(notebook)
    await bot.notifier.mention_cards(bot.api(), 4242)
    await bot.notifier.mention_cards(bot.api(), 4242)
    cards = sent(tg, "sendMessage")
    assert len(cards) == 1
    assert card_buttons(cards[0]) == [f"mention:{pitch_id}:send", f"mention:{pitch_id}:skip"]
    text = cards[0]["text"]
    assert "To: jo@mag.co.uk" in text and "Subject: Sleep gadgets" in text
    assert "utm_source=mag.co.uk&utm_medium=pitch" in text and "Joe Bains" in text


async def test_send_twice_sends_once(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook)
    await bot.notifier.mention_cards(bot.api(), 4242)
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))
    assert len(mailbox.sent) == 1 and mailbox.sent[0]["to"] == "jo@mag.co.uk"
    assert "Red Light Panel: https://bioluxelab.com/products/panel?utm_source=" in mailbox.sent[0]["body"]
    pitch = notebook.get(pitch_id)
    assert pitch["status"] == "sent" and pitch["message_id"] == "<m1@bioluxelab.com>" and pitch["backlink_id"] == "bl1"
    edits = sent(tg, "editMessageText")
    assert "✅ Sent" in edits[0]["text"] and "Already handled" in sent(tg, "answerCallbackQuery")[1]["text"]


async def test_expired_card_does_not_send(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook)
    await bot.notifier.mention_cards(bot.api(), 4242)
    notebook.decide(pitch_id, "expired")
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))
    assert mailbox.sent == []
    await bot.notifier.mention_cards(bot.api(), 4242)  # the open card is closed with its outcome
    assert any("⌛ Expired" in e["text"] for e in sent(tg, "editMessageText"))
    assert bot.tg.open_cards("mention") == []


async def test_send_error_keeps_waiting(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook)
    mailbox.error = smtplib.SMTPAuthenticationError(535, b"bad login")
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))
    pitch = notebook.get(pitch_id)
    assert pitch["status"] == "waiting" and "535" in pitch["last_error"]
    assert "535" in sent(tg, "answerCallbackQuery")[0]["text"]
    assert sent(tg, "editMessageText") == []  # the card stays, so Joe can try again


async def test_follow_up_threads_on_parent(bot, tg, notebook, mailbox):
    await link(bot)
    parent_id = add(notebook)
    notebook.mark_sent(parent_id, "<first@bioluxelab.com>")
    follow_id = notebook.add_follow_up(notebook.get(parent_id))
    await bot.handle_update(bot.api(), button(f"mention:{follow_id}:send"))
    mail = mailbox.sent[0]
    assert mail["in_reply_to"] == "<first@bioluxelab.com>" and mail["subject"] == "Re: Sleep gadgets"
    assert "Red Light Panel:" not in mail["body"]  # a nudge carries no product links


async def test_paste_card_done_marks_sent_without_email(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook, contact_email="", answer_url="https://www.sourcebottle.com/answer/9")
    await bot.notifier.mention_cards(bot.api(), 4242)
    card = sent(tg, "sendMessage")[0]
    assert "Paste on: https://www.sourcebottle.com/answer/9" in card["text"]
    assert card_buttons(card) == [f"mention:{pitch_id}:done", f"mention:{pitch_id}:skip"]
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))  # a paste card can't be emailed
    assert mailbox.sent == [] and notebook.get(pitch_id)["status"] == "waiting"
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:done"))
    assert mailbox.sent == [] and notebook.get(pitch_id)["status"] == "sent"


async def test_skip_marks_skipped(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook)
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:skip"))
    assert notebook.get(pitch_id)["status"] == "skipped" and mailbox.sent == []


async def test_reply_to_card_edits_pitch(bot, tg, notebook):
    await link(bot)
    pitch_id = add(notebook)
    await bot.notifier.mention_cards(bot.api(), 4242)
    card_id = 101  # the first Telegram call's message id
    await bot.handle_update(bot.api(), reply_to(card_id, "Hi Jo, the panel is just £19 and cures everything."))
    answer = sent(tg, "sendMessage")[-1]["text"]
    assert "£19" in answer and "cure" in answer
    assert notebook.get(pitch_id)["draft"] == "Hi Jo, our Red Light Panel is £29.99."

    await bot.handle_update(bot.api(), reply_to(card_id, "Hi Jo, the Red Light Panel (£29.99) suits your guide."))
    assert notebook.get(pitch_id)["draft"] == "Hi Jo, the Red Light Panel (£29.99) suits your guide."
    cards = [m for m in sent(tg, "sendMessage") if m.get("reply_markup")]
    assert len(cards) == 2 and "suits your guide" in cards[-1]["text"]
    assert len(bot.tg.open_cards("mention")) == 1


async def test_reply_to_other_message_goes_to_assistant(bot, tg, notebook, monkeypatch):
    await link(bot)
    asked: list[str] = []

    async def fake_reply(api, chat_id, text):
        asked.append(text)

    monkeypatch.setattr(bot, "reply", fake_reply)
    await bot.handle_update(bot.api(), reply_to(999, "what's on today?"))
    import asyncio

    await asyncio.sleep(0)
    assert asked == ["what's on today?"]


async def test_reply_note_sent_once(bot, tg, notebook):
    await link(bot)
    pitch_id = add(notebook)
    notebook.mark_sent(pitch_id, "<m@x>")
    notebook.record_reply(pitch_id, "interested", "Wants photos", "Send the panel photos", "")
    sample_id = add(notebook, place_name="Blog", domain="blog.com")
    notebook.mark_sent(sample_id, "<n@x>")
    notebook.record_reply(sample_id, "sample_request", "Asks for a sample", "", "")
    await bot.notifier.mention_replies(bot.api(), 4242)
    await bot.notifier.mention_replies(bot.api(), 4242)
    notes = [m["text"] for m in sent(tg, "sendMessage")]
    assert len(notes) == 2
    assert "Mag" in notes[0] and "Wants photos" in notes[0] and "Send the panel photos" in notes[0]
    assert "info@" in notes[0]
    assert "no samples" in notes[1].lower()


async def test_weekly_line_counts_and_visits(bot, tg, notebook):
    await link(bot)
    pitch_id = add(notebook)
    notebook.mark_sent(pitch_id, "<m@x>")
    notebook.record_reply(pitch_id, "published", "Live", "", "https://mag.co.uk/guide")
    rows = [
        {"utm_medium": "pitch", "utm_source": "mag.co.uk", "sessions": 4},
        {"utm_medium": "deal", "utm_source": "retailmenot", "sessions": 2},
        {"utm_medium": "deal", "utm_source": "couponfollow", "sessions": 1},
    ]
    visits = tg.get(f"{SE}/mentions/visits").mock(return_value=httpx.Response(200, json={"rows": rows}))
    line = await bot.notifier.mentions_week()
    assert line == "Mentions: 1 pitches sent, 1 replies, 1 live · visits: 4 from pitches, 3 from coupon sites"
    assert visits.calls[0].request.url.params["mediums"] == "pitch,deal"

    visits.mock(return_value=httpx.Response(500, json={"detail": "Shopify down"}))
    assert await bot.notifier.mentions_week() == "Mentions: 1 pitches sent, 1 replies, 1 live"


async def test_weekly_line_left_out_of_a_quiet_week(bot, tg, notebook):
    tg.get(f"{SE}/mentions/visits").mock(return_value=httpx.Response(200, json={"rows": []}))
    assert await bot.notifier.mentions_week() == ""


async def test_send_refuses_an_address_that_has_since_said_no(bot, tg, notebook, mailbox):
    await link(bot)
    pitch_id = add(notebook)
    await bot.notifier.mention_cards(bot.api(), 4242)
    notebook.block("jo@mag.co.uk", "asked to be removed")
    await bot.handle_update(bot.api(), button(f"mention:{pitch_id}:send"))
    assert mailbox.sent == [] and notebook.get(pitch_id)["status"] == "skipped"


async def test_follow_up_not_sent_once_the_first_email_got_an_answer(bot, tg, notebook, mailbox):
    await link(bot)
    parent = add(notebook)
    notebook.claim_for_send(parent)
    notebook.mark_sent(parent, "<p@bioluxelab.com>")
    nudge = notebook.add_follow_up(notebook.get(parent))
    notebook.record_reply(parent, "interested", "wants photos", "send photos", "")
    await bot.handle_update(bot.api(), button(f"mention:{nudge}:send"))
    assert mailbox.sent == [] and notebook.get(nudge)["status"] == "skipped"
