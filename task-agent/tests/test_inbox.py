"""Inbox assistant: what is sent without Joe, what is held for him, and the Telegram card."""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage

import pytest

from task_agent import inbox
from task_agent.db import iso, now
from task_agent.inbox import Inbox, InboxStore, Review, Triage, load_config, parse_mail, reply_problems
from task_agent.telegram import inbox as inbox_tg

BOX = "info@joebains.com"
GOOD = "Hi Sam, thanks for getting in touch. Which date is the event, and how many people are you expecting?"


def raw(**headers: str) -> bytes:
    message = EmailMessage()
    base = {
        "From": "Sam <sam@example.com>",
        "To": BOX,
        "Subject": "Comedy night",
        "Message-ID": "<1@example.com>",
        "Authentication-Results": "mail.themedicalpark.com; dmarc=pass",
        "Date": now().strftime("%a, %d %b %Y %H:%M:%S +0000"),
    }
    for name, value in {**base, **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
        message[name] = value
    message.set_content("Could you host our comedy night?")
    return message.as_bytes()


class FakeMailbox:
    mails: list[dict] = []
    earlier: list[tuple] = []
    sent: list[tuple] = []
    junked: list[str] = []
    fail = False

    def __init__(self, config, box) -> None:
        self.box = box

    def new_mail(self, seen):
        return [m for m in self.mails if self.box.address == BOX and m["message_id"] not in seen]

    def sent_to(self, address):
        return list(self.earlier)

    def to_junk(self, uid):
        self.junked.append(uid)

    def send(self, row, body):
        if FakeMailbox.fail:
            raise OSError("down")
        self.sent.append((row["reply_to"], body))
        return f"<ours{len(self.sent)}@joebains.com>"


class FakeBrain:
    def __init__(self, action="reply", reply=GOOD, safe=True) -> None:
        self.answer = Triage(category="enquiry", action=action, summary="Sam wants a host", reply=reply)
        self.safe = safe

    async def triage(self, *_):
        return self.answer

    async def review(self, *_):
        return Review(safe=self.safe, problem="" if self.safe else "it promises a date")


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    for name in ("mails", "earlier", "sent", "junked"):
        monkeypatch.setattr(FakeMailbox, name, [])
    monkeypatch.setattr(FakeMailbox, "fail", False)
    monkeypatch.setattr(inbox, "Mailbox", FakeMailbox)
    return FakeMailbox


@pytest.fixture
def config():
    return load_config().model_copy(update={"auto_reply_from": now() - timedelta(days=1)})


async def run(store, config, brain=None, **headers):
    FakeMailbox.mails.append(parse_mail(b"7", raw(**headers)))
    await Inbox(store, config, brain or FakeBrain(), FakeMailbox).check()
    return InboxStore(store).since(now() - timedelta(hours=1))[-1]


async def test_simple_reply_is_sent_once_as_the_assistant(store, config):
    assert (await run(store, config))["status"] == "sent"
    await Inbox(store, config, FakeBrain(), FakeMailbox).check()
    [(to, body)] = FakeMailbox.sent
    assert to == "sam@example.com" and body.startswith(GOOD) and "AI assistant" in body


@pytest.mark.parametrize(
    ("headers", "brain", "why"),
    [
        ({}, FakeBrain("ask_joe"), ""),
        ({}, FakeBrain(safe=False), "promises a date"),
        ({}, FakeBrain(reply="Hi Sam, that would be £200 for the evening, see you then."), "number"),
        ({"Authentication-Results": "x; dmarc=fail"}, None, "verified"),
        ({"Reply-To": "victim@elsewhere.com"}, None, "different address"),
        ({"Date": "Mon, 07 Dec 2026 10:00:00 +0000"}, None, "before automatic replies"),
        ({"List-Unsubscribe": "<https://x.com>"}, None, ""),
        ({"Auto-Submitted": "auto-replied"}, None, ""),
        ({"From": "no-reply@example.com"}, None, ""),
    ],
)
async def test_held_for_joe(store, config, headers, brain, why):
    row = await run(store, config, brain, **headers)
    assert row["status"] == "waiting" and why in row["reason"] and FakeMailbox.sent == []


async def test_stops_after_two_replies_to_one_person(store, config):
    for n in range(3):
        row = await run(store, config, Message_ID=f"<{n}@example.com>")
        FakeMailbox.earlier = [(f"<ours{i + 1}@joebains.com>", now() - timedelta(days=1)) for i in range(n + 1)]
    assert len(FakeMailbox.sent) == 2 and row["status"] == "waiting"


async def test_hands_over_when_joe_is_in_the_conversation(store, config):
    FakeMailbox.earlier = [("<joe@phone>", now() - timedelta(days=2))]
    assert "already talking" in (await run(store, config))["reason"]


async def test_junk_moves_unless_joe_wrote_to_them(store, config):
    assert (await run(store, config, FakeBrain("junk")))["status"] == "junked"
    FakeMailbox.earlier = [("<joe@phone>", now() - timedelta(days=2))]
    assert (await run(store, config, FakeBrain("junk"), Message_ID="<2@x>"))["status"] == "left"
    assert FakeMailbox.junked == ["7"]


async def test_answers_to_other_jobs_are_left_alone(store, config, monkeypatch):
    monkeypatch.setattr(InboxStore, "other_jobs_ids", lambda self: {"<pitch@bioluxelab.com>"})
    row = await run(store, config, In_Reply_To="<pitch@bioluxelab.com>")
    assert row["status"] == "left" and FakeMailbox.sent == []


async def test_a_waiting_email_closes_when_joe_answers_it_himself(store, config):
    row = await run(store, config, FakeBrain("ask_joe"))
    FakeMailbox.earlier = [("<joe@phone>", now() + timedelta(minutes=1))]
    await Inbox(store, config, FakeBrain(), FakeMailbox).check()
    assert InboxStore(store).get(row["id"])["status"] == "answered"


async def test_one_broken_mailbox_is_reported(store, config, monkeypatch):
    monkeypatch.setattr(FakeMailbox, "new_mail", lambda self, seen: 1 / 0)
    await Inbox(store, config, FakeBrain(), FakeMailbox).check()
    assert len(InboxStore(store).failing()) == len(config.mailboxes)
    assert "couldn't be checked" in "\n".join(inbox_tg.summary_lines(store))


async def test_card_send_edit_and_ignore(store, config):
    row = await run(store, config, FakeBrain("ask_joe"))
    assert "Draft reply" in inbox_tg.card_text(row)
    FakeMailbox.fail = True
    assert (await inbox_tg.send_draft(store, row["id"])).startswith("Not sent")
    FakeMailbox.fail = False
    assert inbox_tg.edit(store, row["id"], "Yes, call me.").startswith("Draft updated")
    assert await inbox_tg.send_draft(store, row["id"]) == "Sent to sam@example.com"
    assert "already dealt with" in await inbox_tg.send_draft(store, row["id"])
    [(_, body)] = FakeMailbox.sent
    assert body == "Yes, call me.\n\nJoe Bains\n"
    assert "already" in inbox_tg.ignore(store, row["id"])


async def test_interrupted_send_goes_to_joe_not_out_again(store, config):
    row = await run(store, config, FakeBrain("ask_joe"))
    book = InboxStore(store)
    book.update(row["id"], status="sending")
    book.recover_interrupted()
    assert "look in Sent" in book.get(row["id"])["reason"]


def test_reply_problems():
    mail = {"subject": "Order 1042", "text": "Where is it?"}
    facts = ["Track at https://bioluxelab.com/policies/shipping-policy", "UK delivery takes 3-14 days"]
    ok = "Hi, order 1042 should take 3-14 days: https://bioluxelab.com/policies/shipping-policy."
    assert reply_problems(ok, facts, mail) == []
    assert "link" in reply_problems("Hello, please look here: https://evil.com/pay", facts, mail)[0]
    assert "gap" in reply_problems("Hello [name], thanks for getting in touch.", facts, mail)[0]
    assert "money" in reply_problems("Hello, we will gladly refund your order.", facts, mail)[0]


def test_live_settings_load_and_other_jobs_query_runs(store):
    assert {b.address for b in load_config().mailboxes} >= {BOX, "info@bioluxelab.com"}
    assert InboxStore(store).other_jobs_ids() == set()
    assert iso(now())


async def test_a_genuine_newsletter_is_not_junk(store, config):
    row = await run(store, config, FakeBrain("junk"), List_Unsubscribe="<https://ents24.com/u>")
    assert row["status"] == "left" and FakeMailbox.junked == []


async def test_the_models_own_sign_off_is_dropped(store, config):
    await run(store, config, FakeBrain(reply=GOOD + "\n\nBest wishes,\nJoe"))
    assert FakeMailbox.sent[0][1].startswith(GOOD + "\n\nJoe's assistant")


async def test_an_answer_to_an_unknown_email_is_held(store, config):
    row = await run(store, config, In_Reply_To="<rewritten@amazonses.com>")
    assert row["status"] == "waiting" and "no record" in row["reason"]
