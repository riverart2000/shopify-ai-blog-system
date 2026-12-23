"""The inbox assistant on Telegram: one card per email that needs Joe (Send / Ignore, or Done when there is no
draft), a reply to a card replaces the draft, and a few lines in the morning summary."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from task_agent import inbox
from task_agent.db import JobStore, now
from task_agent.inbox import InboxError, InboxStore

CARD = "inbox"
OUTCOMES = {"sent_by_joe": "✅ Sent", "ignored": "⏭ Ignored", "answered": "✅ You answered this one"}


def card_text(row: dict[str, Any]) -> str:
    lines = [
        f"📧 {row['subject'] or '(no subject)'}",
        f"From {row['from_name'] or row['from_address']} <{row['from_address']}>",
        f"To {row['mailbox']}, {row['received_at'][:10]}",
        "",
        row["summary"],
        "",
        f"They wrote:\n{row['body'][:900]}",
    ]
    if row["draft"]:
        if row["reply_to"] != row["from_address"]:
            lines += ["", f"⚠️ The reply goes to {row['reply_to']}"]
        lines += ["", f"Draft reply:\n{row['draft']}"]
    if row["reason"]:
        lines += ["", f"Why I'm asking: {row['reason']}."]
    lines += ["", "To write your own answer, reply to this message with it."]
    return "\n".join(lines)


def card_buttons(row: dict[str, Any]) -> list[list[dict[str, str]]]:
    ref = row["id"]
    if not row["draft"]:
        return [[{"text": "👍 Done", "callback_data": f"inbox:{ref}:ignore"}]]
    return [
        [
            {"text": "✅ Send", "callback_data": f"inbox:{ref}:send"},
            {"text": "⏭ Ignore", "callback_data": f"inbox:{ref}:ignore"},
        ]
    ]


async def send_draft(store: JobStore, row_id: int) -> str:
    book, config = InboxStore(store), inbox.load_config()
    row = book.get(row_id)
    box = next((b for b in config.mailboxes if b.address == row["mailbox"]), None)
    if box is None:
        raise InboxError(f"{row['mailbox']} is no longer in config/inbox.json")
    # Joe read this one, so it goes out in his name. Claimed first, so a double tap sends once.
    if not book.update(row_id, only_from="waiting", status="sending", voice="joe", reason=""):
        return "This one was already dealt with."
    await inbox.deliver(book, config, inbox.Mailbox(config, box), row_id, "sent_by_joe")
    row = book.get(row_id)
    if row["status"] != "sent_by_joe":
        return f"Not sent: {row['reason']}. The card still works, so you can try again."
    return f"Sent to {row['reply_to']}"


def ignore(store: JobStore, row_id: int) -> str:
    done = InboxStore(store).update(row_id, only_from="waiting", status="ignored")
    return "Ignored, nothing sent" if done else "This one was already dealt with."


def edit(store: JobStore, row_id: int, text: str) -> str:
    done = InboxStore(store).update(row_id, only_from="waiting", draft=text.strip(), voice="joe", reason="")
    return "Draft updated. Check the new card and tap Send." if done else "This one was already dealt with."


def summary_lines(store: JobStore) -> list[str]:
    """What happened to Joe's email in the last day, for the morning summary."""
    book = InboxStore(store)
    rows = book.since(now() - timedelta(days=1))
    waiting, failing = book.waiting(), book.failing()
    if not rows and not waiting and not failing:
        return []
    count = Counter(r["status"] for r in rows)
    lines = [f"\n📧 Email: {count['sent']} answered for you, {len(waiting)} waiting for you, {count['junked']} to Junk"]
    lines += [f"  ↩ {r['from_name'] or r['from_address']}: {r['summary']}" for r in rows if r["status"] == "sent"]
    lines += [f"  🗑 {r['from_address']}: {r['subject'][:70]}" for r in rows if r["status"] == "junked"][:10]
    lines += [f"  ⚠️ {f['mailbox']} couldn't be checked: {f['error']}" for f in failing]
    return lines
