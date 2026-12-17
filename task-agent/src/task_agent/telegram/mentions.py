"""The mentions engine on Telegram: one card per pitch (Send / Skip, or Done / Skip when Joe pastes it into a
service's own page), a reply to a card replaces the pitch, and one note per reply that came back."""

from __future__ import annotations

from typing import Any

import structlog

from task_agent import mentions
from task_agent.db import JobStore
from task_agent.mentions import MentionsError, MentionStore, compose
from task_agent.social import SocialClient, SocialError
from task_agent.tasks.mentions import _backlink, check_text, pitch_problems

log = structlog.get_logger(__name__)

CARD = "mention"
REPLY = "mention-reply"


def notebook(store: JobStore) -> MentionStore:
    return MentionStore(store, mentions.load_config())


def card_text(pitch: dict[str, Any], config: Any) -> str:
    """What Joe sees: where it goes, why it fits, and the whole email as it will be sent."""
    body = compose(pitch["draft"], pitch["products"], pitch["domain"], config)
    to = f"To: {pitch['contact_email']}" if pitch["contact_email"] else f"Paste on: {pitch['answer_url']}"
    head = "Follow-up" if pitch["kind"] == "follow_up" else ("Request" if pitch["source"] == "request" else "Guide")
    return "\n".join(
        [
            f"📰 {head} — {pitch['place_name']} ({pitch['market']})",
            pitch["place_url"],
            f"Why: {pitch['why']}" if pitch["why"] else "",
            to,
            f"Subject: {pitch['subject']}",
            "",
            body,
            "",
            "Reply to this message with new text to change the pitch.",
        ]
    ).replace("\n\n\n", "\n\n")


def card_buttons(pitch: dict[str, Any]) -> list[list[dict[str, str]]]:
    first = ("✅ Send", "send") if pitch["contact_email"] else ("✅ Done, I pasted it", "done")
    return [
        [
            {"text": first[0], "callback_data": f"mention:{pitch['id']}:{first[1]}"},
            {"text": "⏭ Skip", "callback_data": f"mention:{pitch['id']}:skip"},
        ]
    ]


OUTCOMES = {
    "sent": "✅ Sent",
    "skipped": "⏭ Skipped",
    "expired": "⌛ Expired",
    "replied": "✅ Sent (they replied)",
    "declined": "✅ Sent (they said no)",
    "live": "✅ Sent (now live)",
}


async def mark_pasted(store: JobStore, settings: Any, pitch_id: int) -> str:
    """Joe tapped Done on a paste card: the text went onto the service's own page. Nothing is emailed."""
    book = notebook(store)
    pitch = book.get(pitch_id)
    if pitch["contact_email"]:
        return "This one goes by email: tap Send"
    pitch = book.claim_for_send(pitch_id)
    if pitch is None:
        return "Already handled"
    if reason := book.why_not_send(pitch):
        book.decide(pitch_id, "skipped")
        return f"Skipped — {reason}"
    book.mark_sent(pitch_id, "")
    await _save_backlink(settings, book, book.get(pitch_id))
    return "Marked as sent"


async def send_pitch(store: JobStore, settings: Any, pitch_id: int) -> str:
    """Joe tapped Send. Emails it at most once; says what happened."""
    book = notebook(store)
    if not book.get(pitch_id)["contact_email"]:
        return "This one has no email address: paste it on the page, then tap Done"
    pitch = book.claim_for_send(pitch_id)
    if pitch is None:
        return "Already handled"
    if reason := book.why_not_send(pitch):  # since the card was made, they said no or the thread got an answer
        book.decide(pitch_id, "skipped")
        return f"Skipped — {reason}"
    subject, reply_to = pitch["subject"], ""
    if pitch["parent_id"]:
        parent = book.get(pitch["parent_id"])
        subject, reply_to = f"Re: {parent['subject']}", parent["message_id"]
    body = compose(pitch["draft"], pitch["products"], pitch["domain"], book.config)
    try:
        message_id = await mentions.Mailbox(book.config).send(
            pitch["contact_email"], subject, body, in_reply_to=reply_to
        )
    except MentionsError as exc:
        book.release(pitch_id, str(exc))
        return f"Not sent: {exc}"
    except Exception as exc:  # SMTP and network errors: still waiting, Joe can tap Send again
        error = f"{type(exc).__name__}: {exc}"
        book.release(pitch_id, error)
        return f"Not sent: {error}"
    book.mark_sent(pitch_id, message_id)
    await _save_backlink(settings, book, book.get(pitch_id))
    return "Sent"


async def _save_backlink(settings: Any, book: MentionStore, pitch: dict[str, Any]) -> None:
    """The place goes on the SEO Growth page as 'contacted'. A failure here never undoes the send."""
    if pitch["kind"] != "pitch":
        return
    if backlink_id := await _backlink(settings, book.config, pitch, "contacted", ""):
        book.mark_sent(pitch["id"], pitch["message_id"], backlink_id=backlink_id)


def skip_pitch(store: JobStore, pitch_id: int) -> str:
    book = notebook(store)
    if book.get(pitch_id)["status"] != "waiting":
        return "Already handled"
    book.decide(pitch_id, "skipped")
    return "Skipped"


async def edit_pitch(store: JobStore, settings: Any, pitch_id: int, text: str) -> str:
    """Joe replied to a card with new text: it goes through the shop's claim check, then replaces the draft."""
    book = notebook(store)
    pitch = book.get(pitch_id)
    if pitch["status"] != "waiting":
        return "That pitch was already handled, so it wasn't changed."
    text = text.strip()
    if not text:
        return "That reply was empty, so the pitch wasn't changed."
    client = SocialClient(settings)
    try:
        data = await client.get("/mentions/catalogue", store_id=book.config.store_id)
        catalogue = {str(p["product_id"]): p for p in (data or {}).get("products") or []}
        draft = {"market": pitch["market"], "subject": pitch["subject"], "body": text,
                 "product_ids": [str(p["id"]) for p in pitch["products"]]}  # fmt: skip
        issues = pitch_problems(draft, catalogue, book.config) + await check_text(client, book.config, text)
    except SocialError as exc:
        return f"Not changed: the shop's checks couldn't be reached ({exc})."
    if issues:
        return "Not changed — " + "; ".join(issues[:4])
    book.set_draft(pitch_id, text)
    return "Pitch updated. Here it is again:"


def reply_note(pitch: dict[str, Any]) -> str:
    kind = pitch["reply_kind"]
    lines = [f"✉️ Reply from {pitch['place_name']} ({kind.replace('_', ' ')})", pitch["reply_summary"]]
    if kind == "sample_request":
        lines.append("They asked for a sample. No samples are offered — how to answer is up to you.")
    elif pitch["reply_suggested"]:
        lines += ["", "Suggested answer:", pitch["reply_suggested"]]
    if pitch["live_url"]:
        lines.append(f"Live: {pitch['live_url']}")
    lines += ["", "Answer from the info@ mailbox."]
    return "\n".join(line for line in lines if line is not None)


def week_line(counts: dict[str, int], visits: list[dict[str, Any]] | None) -> str:
    """The Monday review's line: what was sent in 7 days and the visits pitches and coupon sites brought."""
    line = f"Mentions: {counts['sent']} pitches sent, {counts['replies']} replies, {counts['live']} live"
    by = {"pitch": 0, "deal": 0}
    for row in visits or []:
        if row.get("utm_medium") in by:
            by[row["utm_medium"]] += int(row.get("sessions") or 0)
    if not any(counts.values()) and not any(by.values()):
        return ""  # a quiet week: no line, rather than "0, 0, 0" every Monday
    if visits is None:
        return line
    return line + f" · visits: {by['pitch']} from pitches, {by['deal']} from coupon sites"
