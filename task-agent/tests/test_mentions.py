"""Mentions engine: settings, pitch text, the notebook and the info@ mailbox."""

from __future__ import annotations

import email
from datetime import timedelta

import pytest
from mention_config import config_dict, write_config

from task_agent import mentions
from task_agent.db import iso, now
from task_agent.mentions import MentionsError, MentionStore, compose, load_config


@pytest.fixture
def config(tmp_path):
    return load_config(write_config(tmp_path))


@pytest.fixture
def notebook(store, config):
    return MentionStore(store, config)


def _pitch(**changes) -> dict:
    return {
        "source": "request",
        "request_key": "haro:1",
        "place_name": "Mag",
        "place_url": "https://mag.co.uk/x",
        "domain": "mag.co.uk",
        "contact_email": "editor@mag.co.uk",
        "answer_url": "",
        "market": "GB",
        "products": [{"product_id": "1", "title": "Lamp", "url": "https://bioluxelab.com/products/lamp"}],
        "subject": "Re: sleep gadgets",
        "draft": "Hello",
        "why": "fits",
        **changes,
    }


def _age(store, pitch_id: int, column: str, days: float) -> None:
    with store._connect() as db:
        db.execute(
            f"UPDATE mention_pitches SET {column} = ? WHERE id = ?", (iso(now() - timedelta(days=days)), pitch_id)
        )


def test_config_requires_every_key(tmp_path):
    data = config_dict()
    del data["run_hour"]
    path = tmp_path / "bad.json"
    path.write_text(__import__("json").dumps(data))
    with pytest.raises(MentionsError, match="run_hour"):
        load_config(path)


def test_compose_adds_links_signature_and_opt_out(config):
    products = [
        {"title": "Lamp", "url": "https://bioluxelab.com/products/lamp"},
        {"title": "Mat", "url": "https://bioluxelab.com/products/mat?variant=2"},
    ]

    text = compose("Hi Sam,\n\nA short note.", products, "example.com", config)

    assert "Lamp: https://bioluxelab.com/products/lamp?utm_source=example.com&utm_medium=pitch" in text
    assert "Mat: https://bioluxelab.com/products/mat?variant=2&utm_source=example.com&utm_medium=pitch" in text
    assert text.endswith(config.opt_out_line)
    lines = text.splitlines()
    i = lines.index("Joe Bains")
    assert lines[i + 1 : i + 3] == ["Founder, Bio Luxe Lab", "bioluxelab.com"]
    assert text.startswith("Hi Sam,")


def test_claim_for_send_is_atomic(notebook):
    pid = notebook.add_pitch(1, _pitch())
    assert notebook.claim_for_send(pid)["status"] == "sending"
    assert notebook.claim_for_send(pid) is None
    notebook.release(pid, "SMTP down")
    again = notebook.get(pid)
    assert again["status"] == "waiting" and again["last_error"] == "SMTP down"


def test_expire_old_after_card_days(store, notebook):
    old = notebook.add_pitch(1, _pitch())
    young = notebook.add_pitch(1, _pitch(request_key="haro:2"))
    _age(store, old, "created_at", 4)
    _age(store, young, "created_at", 2)

    assert notebook.expire_old(now()) == [old]
    assert notebook.get(old)["status"] == "expired"
    assert notebook.get(young)["status"] == "waiting"


def test_follow_up_due_once(store, notebook):
    sent = notebook.add_pitch(1, _pitch())
    notebook.claim_for_send(sent)
    notebook.mark_sent(sent, "<a@bioluxelab.com>")
    _age(store, sent, "sent_at", 8)
    replied = notebook.add_pitch(1, _pitch(request_key="haro:2"))
    notebook.claim_for_send(replied)
    notebook.mark_sent(replied, "<b@bioluxelab.com>")
    _age(store, replied, "sent_at", 8)
    notebook.record_reply(replied, "yes", "wants photos", "send photos", "")

    due = notebook.due_follow_ups(now())
    assert [p["id"] for p in due] == [sent]
    follow = notebook.add_follow_up(due[0])
    assert notebook.get(follow)["kind"] == "follow_up"
    assert notebook.get(follow)["parent_id"] == sent
    assert notebook.due_follow_ups(now()) == []


def test_block_covers_domain(notebook):
    notebook.block("editor@mag.co.uk", "said no")
    notebook.block("blog.com", "said no")
    assert notebook.is_blocked("x@blog.com")
    assert notebook.is_blocked("editor@mag.co.uk")
    assert notebook.is_blocked("blog.com")
    assert not notebook.is_blocked("other@mag.co.uk")


def test_offer_and_settle(notebook):
    assert notebook.offer(1, ["a", "b"]) == ["a", "b"]
    assert notebook.offer(2, ["b", "c"]) == ["c"]
    assert notebook.offer(1, ["a", "b"]) == ["a", "b"]
    notebook.settle(1, done=False)
    assert notebook.offer(3, ["a"]) == ["a"]
    notebook.settle(2, done=True)
    assert notebook.offer(4, ["c"]) == []


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        assert password == "secret"

    def send_message(self, message):
        FakeSMTP.sent.append(message)


class FakeIMAP:
    appended: list = []

    def __init__(self, host, port, timeout=None, ssl_context=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        pass

    def append(self, folder, flags, when, raw):
        FakeIMAP.appended.append((folder, raw))
        return "OK", [b""]


@pytest.mark.asyncio
async def test_send_builds_headers(config, monkeypatch):
    monkeypatch.setattr(mentions.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(mentions.imaplib, "IMAP4_SSL", FakeIMAP)
    FakeSMTP.sent.clear()
    FakeIMAP.appended.clear()
    box = mentions.Mailbox(config)
    box.save_password("secret")

    message_id = await box.send("editor@mag.co.uk", "Sleep gadgets", "Hello", in_reply_to="<x@mag.co.uk>")

    msg = FakeSMTP.sent[0]
    assert msg["From"] == "Joe Bains <info@bioluxelab.com>"
    assert msg["To"] == "editor@mag.co.uk"
    assert msg["In-Reply-To"] == "<x@mag.co.uk>"
    assert msg["References"] == "<x@mag.co.uk>"
    assert msg["Message-ID"] == message_id and message_id.endswith("@bioluxelab.com>")
    folder, raw = FakeIMAP.appended[0]
    assert folder == "Sent"
    assert email.message_from_bytes(raw)["Message-ID"] == message_id


class BrokenIMAP(FakeIMAP):
    def append(self, folder, flags, when, raw):
        raise mentions.imaplib.IMAP4.error("APPEND failed: no such folder")


@pytest.mark.asyncio
async def test_sent_copy_failure_still_counts_as_sent(config, monkeypatch):
    """The email went out over SMTP; failing to file a copy in Sent must not make it look unsent (a resend)."""
    monkeypatch.setattr(mentions.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(mentions.imaplib, "IMAP4_SSL", BrokenIMAP)
    FakeSMTP.sent.clear()
    box = mentions.Mailbox(config)
    box.save_password("secret")
    message_id = await box.send("editor@mag.co.uk", "Sleep gadgets", "Hello")
    assert FakeSMTP.sent and FakeSMTP.sent[0]["Message-ID"] == message_id


def test_compose_without_products_has_no_empty_block(config):
    text = mentions.compose("Just checking.", [], "mag.co.uk", config)
    assert "\n\n\n" not in text and text.startswith("Just checking.\n\nJoe Bains")


def test_pasted_answers_get_no_follow_up(store, notebook):
    pasted = notebook.add_pitch(1, _pitch(contact_email="", answer_url="https://sourcebottle.com/answer/1"))
    notebook.claim_for_send(pasted)
    notebook.mark_sent(pasted, "")
    _age(store, pasted, "sent_at", 8)
    assert notebook.due_follow_ups(now()) == []


def test_expiry_never_touches_a_pitch_being_sent(store, notebook):
    pitch_id = notebook.add_pitch(1, _pitch())
    _age(store, pitch_id, "created_at", 10)
    notebook.claim_for_send(pitch_id)
    notebook.expire_old(now())
    assert notebook.get(pitch_id)["status"] == "sending"


class DigestIMAP(FakeIMAP):
    """One HARO digest, long, in both a plain and an HTML part."""

    def select(self, mailbox="INBOX", readonly=False):
        return "OK", [b"1"]

    def search(self, charset, *criteria):
        return "OK", [b"1"]

    def fetch(self, num, parts):
        msg = email.message.EmailMessage()
        msg["From"] = "HARO <requests@helpareporter.com>"
        msg["Subject"] = "HARO digest"
        msg["Message-ID"] = "<d1@helpareporter.com>"
        msg["Date"] = "Thu, 17 Dec 2026 09:00:00 +0000"
        plain = "\n\n".join(f"{n}) Request {n}: " + "y" * 900 for n in range(1, 41))
        msg.set_content(plain)
        msg.add_alternative("<html><body>" + plain.replace("\n", "<br>") + "</body></html>", subtype="html")
        return "OK", [(b"1 (RFC822)", msg.as_bytes())]


@pytest.mark.asyncio
async def test_long_digest_read_whole_and_once(config, monkeypatch):
    monkeypatch.setattr(mentions.imaplib, "IMAP4_SSL", DigestIMAP)
    box = mentions.Mailbox(config)
    box.save_password("secret")
    [mail] = await box.recent(3)
    assert "40) Request 40" in mail["text"] and mail["text"].count("1) Request 1:") == 1


def test_compose_shows_product_titles_as_plain_text(config):
    products = [{"id": "1", "title": "Knee Brace for Men &amp; Women", "url": "https://bioluxelab.com/products/brace"}]
    text = mentions.compose("Hello there.", products, "mag.co.uk", config)
    assert "Knee Brace for Men & Women: https://" in text and "&amp;" not in text
