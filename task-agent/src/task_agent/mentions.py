"""Mentions engine: the settings file (config/mentions.json; nothing about this feature is set in code), the
notebook in the Task Agent database (every pitch, who said no, which requests were already looked at), the pitch
text code adds around the model's draft (product links, signature, opt-out line) and the info@ mailbox that sends
pitches and reads replies and request digests. The daily run itself is tasks/mentions.py.

Design: docs/superpowers/specs/2026-12-17-mentions-and-deal-sites-design.md
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import html
import imaplib
import json
import smtplib
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from task_agent.affiliate import RunLimits
from task_agent.db import JobStore, iso, now
from task_agent.event_types import _body_text
from task_agent.keychain import get_secret, has_secret, set_secret
from task_agent.tls import tls_context

log = structlog.get_logger(__name__)

MAIL_MAX_CHARS = 400_000  # a safety cap on one email's text, far above any digest; not a setting

ROOT = Path(__file__).resolve().parents[2]
SECRET = "mentions:mailbox"  # Keychain entry for info@'s password (IMAP and SMTP use the same one)
STATUSES = ("waiting", "sending", "sent", "skipped", "expired", "replied", "declined", "live")


class MentionsError(ValueError):
    """Something Joe can fix: a setting, the mailbox, a missing password. The message says what."""


class Sender(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    name: str = Field(min_length=1)
    title: str
    site: str
    address: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    imap_host: str = Field(min_length=1)
    imap_port: int = Field(gt=0, lt=65536)
    smtp_host: str = Field(min_length=1)
    smtp_port: int = Field(gt=0, lt=65536)
    sent_folder: str = Field(min_length=1)


class Bluesky(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    search_url: str = Field(pattern=r"^https://")
    queries: list[str]
    days: int = Field(ge=1)
    limit: int = Field(ge=1, le=100)


class MentionsConfig(BaseModel):
    """config/mentions.json. Every key is required: there are no built-in values."""

    model_config = ConfigDict(strict=True, extra="forbid")

    store_id: str = Field(min_length=1)
    shop_url: str = Field(pattern=r"^https://")
    run_hour: int = Field(ge=0, le=23)
    check_seconds: int = Field(ge=30)  # how often the worker checks whether today's run is due
    timezone: str
    pitches_per_day: int = Field(ge=0)
    card_days: int = Field(ge=1)
    follow_up_days: int = Field(ge=1)
    place_gap_days: int = Field(ge=0)
    max_words: int = Field(ge=20)
    max_request_chars: int = Field(ge=100)
    inbox_days: int = Field(ge=1)
    utm_medium: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    deal_medium: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    sender: Sender
    opt_out_line: str = Field(min_length=1)
    follow_up_text: str = Field(min_length=1)
    opt_out_words: list[str]
    digest_senders: list[str]
    bluesky: Bluesky
    limits: RunLimits


def load_config(path: Path | None = None) -> MentionsConfig:
    path = path or ROOT / "config" / "mentions.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise MentionsError(f"The mentions settings file {path} can't be read ({type(exc).__name__}).") from exc
    try:
        return MentionsConfig.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}" for error in exc.errors())
        raise MentionsError(f"The mentions settings file {path} needs fixing: {problems}") from exc


def tracked(url: str, domain: str, medium: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}utm_source={domain}&utm_medium={medium}"


def compose(draft: str, products: list[dict], place_domain: str, config: MentionsConfig) -> str:
    """The email as sent: the model's draft, then code's product links, signature and opt-out line."""
    # shop titles can arrive HTML-escaped ("Men &amp; Women"); an email is plain text
    links = [f"{html.unescape(p['title'])}: {tracked(p['url'], place_domain, config.utm_medium)}" for p in products]
    signature = [config.sender.name, config.sender.title, config.sender.site]
    parts = [draft.strip(), "\n".join(links), "\n".join(line for line in signature if line), config.opt_out_line]
    return "\n\n".join(part for part in parts if part)


def domain_of(value: str) -> str:
    value = value.strip().lower()
    host = value.rsplit("@", 1)[-1] if "@" in value else value
    return host.removeprefix("www.")


class MentionStore:
    """The notebook: tables mention_pitches, mention_blocked, mention_seen (db.SCHEMA)."""

    def __init__(self, store: JobStore, config: MentionsConfig) -> None:
        self.store = store
        self.config = config

    # ── pitches ────────────────────────────────────────────────────────────

    def add_pitch(self, job_id: int, pitch: dict[str, Any]) -> int:
        stamp = iso(now())
        with self.store._connect() as db:
            cur = db.execute(
                """INSERT INTO mention_pitches (job_id, parent_id, kind, source, request_key, place_name, place_url,
                   domain, contact_email, answer_url, market, products_json, subject, draft, why, status, created_at,
                   updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?)""",
                (
                    job_id,
                    pitch.get("parent_id"),
                    pitch.get("kind", "pitch"),
                    pitch["source"],
                    pitch.get("request_key", ""),
                    pitch["place_name"],
                    pitch["place_url"],
                    domain_of(pitch["domain"]),
                    pitch.get("contact_email", ""),
                    pitch.get("answer_url", ""),
                    pitch["market"],
                    json.dumps(pitch["products"]),
                    pitch["subject"],
                    pitch["draft"],
                    pitch.get("why", ""),
                    stamp,
                    stamp,
                ),
            )
            return int(cur.lastrowid or 0)

    def get(self, pitch_id: int) -> dict[str, Any]:
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM mention_pitches WHERE id = ?", (pitch_id,)).fetchone()
        if row is None:
            raise MentionsError(f"There is no pitch {pitch_id}.")
        return _pitch(row)

    def waiting(self) -> list[dict[str, Any]]:
        with self.store._connect() as db:
            rows = db.execute("SELECT * FROM mention_pitches WHERE status = 'waiting' ORDER BY id").fetchall()
        return [_pitch(r) for r in rows]

    def claim_for_send(self, pitch_id: int) -> dict[str, Any] | None:
        """waiting → sending in one statement, so two taps on Send can't send twice."""
        with self.store._connect() as db:
            cur = db.execute(
                "UPDATE mention_pitches SET status = 'sending', updated_at = ? WHERE id = ? AND status = 'waiting'",
                (iso(now()), pitch_id),
            )
        return self.get(pitch_id) if cur.rowcount else None

    def mark_sent(self, pitch_id: int, message_id: str, backlink_id: str = "") -> None:
        stamp = iso(now())
        self._update(
            pitch_id,
            status="sent",
            message_id=message_id,
            backlink_id=backlink_id,
            sent_at=stamp,
            decided_at=stamp,
            last_error="",
        )

    def release(self, pitch_id: int, error: str) -> None:
        with self.store._connect() as db:
            db.execute(
                "UPDATE mention_pitches SET status = 'waiting', last_error = ?, updated_at = ? "
                "WHERE id = ? AND status = 'sending'",
                (error[:500], iso(now()), pitch_id),
            )

    def decide(self, pitch_id: int, status: str) -> None:
        if status not in STATUSES:
            raise MentionsError(f"Unknown pitch status {status!r}.")
        self._update(pitch_id, status=status, decided_at=iso(now()))

    def set_draft(self, pitch_id: int, draft: str) -> None:
        self._update(pitch_id, draft=draft)

    def expire_old(self, at: datetime) -> list[int]:
        cutoff = iso(at - timedelta(days=self.config.card_days))
        with self.store._connect() as db:
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM mention_pitches WHERE status = 'waiting' AND created_at < ? ORDER BY id",
                    (cutoff,),
                ).fetchall()
            ]
            db.executemany(
                "UPDATE mention_pitches SET status = 'expired', updated_at = ? WHERE id = ? AND status = 'waiting'",
                [(iso(at), i) for i in ids],
            )
        return ids

    def due_follow_ups(self, at: datetime) -> list[dict[str, Any]]:
        """Sent first pitches with no answer after follow_up_days and no follow-up yet: one nudge, never two."""
        cutoff = iso(at - timedelta(days=self.config.follow_up_days))
        with self.store._connect() as db:
            rows = db.execute(
                """SELECT * FROM mention_pitches p WHERE kind = 'pitch' AND status = 'sent' AND sent_at < ?
                   AND contact_email != ''
                   AND NOT EXISTS (SELECT 1 FROM mention_pitches f WHERE f.parent_id = p.id) ORDER BY id""",
                (cutoff,),
            ).fetchall()
        return [_pitch(r) for r in rows if not self.is_blocked(r["contact_email"] or r["domain"])]

    def guides_to_check(self, at: datetime) -> list[dict[str, Any]]:
        """Guide pitches sent within place_gap_days that aren't live yet (is the shop on the page now?)."""
        cutoff = iso(at - timedelta(days=self.config.place_gap_days))
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT * FROM mention_pitches WHERE source = 'guide' AND kind = 'pitch' AND status IN ('sent', "
                "'replied') AND sent_at >= ? ORDER BY id",
                (cutoff,),
            ).fetchall()
        return [_pitch(r) for r in rows]

    def add_follow_up(self, parent: dict[str, Any]) -> int:
        subject = parent["subject"] if parent["subject"].lower().startswith("re:") else f"Re: {parent['subject']}"
        return self.add_pitch(
            parent["job_id"],
            {
                **parent,
                "kind": "follow_up",
                "parent_id": parent["id"],
                "subject": subject,
                "draft": self.config.follow_up_text,
                "products": [],
                "why": "No answer to the first email.",
            },
        )

    def by_message_id(self, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        wanted = [i.strip() for i in ids if i and i.strip()]
        if not wanted:
            return {}
        with self.store._connect() as db:
            rows = db.execute(
                f"SELECT * FROM mention_pitches WHERE message_id IN ({','.join('?' * len(wanted))})",
                wanted,
            ).fetchall()
        return {r["message_id"]: _pitch(r) for r in rows}

    def record_reply(self, pitch_id: int, kind: str, summary: str, suggested: str, live_url: str) -> None:
        """`kind` is the reply note's (interested, question, declined, published, sample_request, ...)."""
        status = {"declined": "declined", "published": "live"}.get(kind, "replied")
        self._update(
            pitch_id,
            status=status,
            reply_kind=kind,
            reply_summary=summary[:1000],
            reply_suggested=suggested[:2000],
            live_url=live_url,
            replied_at=iso(now()),
        )

    def _update(self, pitch_id: int, **values: Any) -> None:
        values["updated_at"] = iso(now())
        sets = ", ".join(f"{name} = ?" for name in values)
        with self.store._connect() as db:
            db.execute(f"UPDATE mention_pitches SET {sets} WHERE id = ?", (*values.values(), pitch_id))

    # ── who said no ───────────────────────────────────────────────────────

    def block(self, value: str, reason: str) -> None:
        with self.store._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO mention_blocked (value, reason, created_at) VALUES (?, ?, ?)",
                (value.strip().lower(), reason[:300], iso(now())),
            )

    def is_blocked(self, email_or_domain: str) -> bool:
        value = email_or_domain.strip().lower()
        if not value:
            return False
        with self.store._connect() as db:
            row = db.execute(
                "SELECT 1 FROM mention_blocked WHERE value IN (?, ?)", (value, domain_of(value))
            ).fetchone()
        return row is not None

    # ── pacing ────────────────────────────────────────────────────────────

    def recent_places(self, days: int, at: datetime) -> set[str]:
        """Who was written to in the last `days` (sent, or waiting on Joe): for a guide its site, for a request the
        writer's address (many requests share one service's site, e.g. bsky.app or helpareporter.com)."""
        cutoff = iso(at - timedelta(days=days))
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT CASE WHEN source = 'request' THEN lower(contact_email) ELSE domain END FROM "
                "mention_pitches WHERE kind = 'pitch' AND created_at >= ? AND status NOT IN ('skipped', 'expired')",
                (cutoff,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def stop_waiting_for(self, pitch: dict[str, Any]) -> None:
        """The first email got an answer (or a no): its follow-up card, and any card to a blocked address, must
        never go out."""
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT id, contact_email, domain FROM mention_pitches WHERE status = 'waiting' AND "
                "(parent_id = ? OR lower(contact_email) = lower(?))",
                (pitch["id"], pitch["contact_email"] or "\x00"),
            ).fetchall()
        for row in rows:
            if row["id"] != pitch["id"]:
                self.decide(row["id"], "skipped")

    def why_not_send(self, pitch: dict[str, Any]) -> str:
        """'' when this pitch may still go out; otherwise why not (said no since, or the thread was answered)."""
        if pitch["contact_email"] and self.is_blocked(pitch["contact_email"]):
            return f"{pitch['contact_email']} asked not to be contacted"
        if self.is_blocked(pitch["domain"]) and pitch["source"] == "guide":
            return f"{pitch['domain']} asked not to be contacted"
        if pitch["parent_id"] and self.get(pitch["parent_id"])["status"] != "sent":
            return "the first email already got an answer"
        return ""

    def sent_today(self, today: date) -> int:
        """First pitches made today (shown to Joe or sent); follow-ups don't count."""
        start = datetime.combine(today, datetime.min.time(), tzinfo=UTC)
        with self.store._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM mention_pitches WHERE kind = 'pitch' AND created_at >= ? AND created_at < ?",
                (iso(start), iso(start + timedelta(days=1))),
            ).fetchone()
        return int(row[0])

    # ── requests already looked at ────────────────────────────────────────

    def offer(self, job_id: int, keys: list[str], data: dict[str, dict] | None = None) -> list[str]:
        """The keys this job may work on: new ones (now held by it, with their `data`) and ones it already holds."""
        stamp = iso(now())
        free: list[str] = []
        with self.store._connect() as db:
            for key in dict.fromkeys(keys):
                db.execute(
                    "INSERT OR IGNORE INTO mention_seen (key, job_id, done, data, created_at) VALUES (?, ?, 0, ?, ?)",
                    (key, job_id, json.dumps((data or {}).get(key) or {}), stamp),
                )
                row = db.execute("SELECT job_id, done FROM mention_seen WHERE key = ?", (key,)).fetchone()
                if row["job_id"] == job_id and not row["done"]:
                    free.append(key)
        return free

    def offered(self, job_id: int, prefix: str) -> dict[str, dict]:
        """What this job was offered whose key starts with `prefix`, with the data saved for each."""
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT key, data FROM mention_seen WHERE job_id = ? AND key LIKE ? AND done = 0",
                (job_id, prefix.replace("%", "") + "%"),
            ).fetchall()
        return {r["key"]: json.loads(r["data"] or "{}") for r in rows}

    def settle(self, job_id: int, done: bool) -> None:
        """A finished run keeps its keys; a failed one lets the next run look at them again."""
        with self.store._connect() as db:
            if done:
                db.execute("UPDATE mention_seen SET done = 1 WHERE job_id = ?", (job_id,))
            else:
                db.execute("DELETE FROM mention_seen WHERE job_id = ? AND done = 0", (job_id,))

    def replied(self) -> list[dict[str, Any]]:
        """Pitches that got an answer (Joe gets one note per reply, tracked on the Telegram side)."""
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT * FROM mention_pitches WHERE replied_at IS NOT NULL AND reply_kind != '' ORDER BY replied_at"
            ).fetchall()
        return [_pitch(r) for r in rows]

    # ── the weekly line ───────────────────────────────────────────────────

    def week(self, at: datetime) -> dict[str, int]:
        cutoff = iso(at - timedelta(days=7))
        with self.store._connect() as db:
            sent = db.execute(
                "SELECT COUNT(*) FROM mention_pitches WHERE kind = 'pitch' AND sent_at >= ?", (cutoff,)
            ).fetchone()[0]
            replies = db.execute("SELECT COUNT(*) FROM mention_pitches WHERE replied_at >= ?", (cutoff,)).fetchone()[0]
            live = db.execute(
                "SELECT COUNT(*) FROM mention_pitches WHERE status = 'live' AND replied_at >= ?", (cutoff,)
            ).fetchone()[0]
        return {"sent": int(sent), "replies": int(replies), "live": int(live)}


def _mail_text(message: Any) -> str:
    """The plain-text part when there is one (a HARO digest is long: read it whole, and only once, not plain + HTML);
    otherwise the HTML as text. Digests are split and each request trimmed later (tasks.mentions)."""
    part = message.get_body(preferencelist=("plain",))
    if part is not None:
        try:
            return str(part.get_content())[:MAIL_MAX_CHARS]
        except (LookupError, ValueError):
            pass
    return _body_text(message)[:MAIL_MAX_CHARS]


def _pitch(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["products"] = json.loads(data.pop("products_json") or "[]")
    return data


# ── the info@ mailbox ───────────────────────────────────────────────────────


class Mailbox:
    """info@bioluxelab.com: sends pitches over SMTP (with a copy in the Sent folder) and reads replies and
    request digests over IMAP. Its own Keychain entry: the agent's other mailboxes are left alone."""

    def __init__(self, config: MentionsConfig) -> None:
        self.config = config
        self.sender = config.sender

    def has_password(self) -> bool:
        return has_secret(SECRET)

    def save_password(self, password: str) -> None:
        if not password:
            raise MentionsError("Give the mailbox password.")
        set_secret(SECRET, password)

    def _password(self) -> str:
        password = get_secret(SECRET) or ""
        if not password:
            raise MentionsError("The info@ mailbox password isn't saved (Task Agent: mentions mailbox).")
        return password

    def _imap(self) -> imaplib.IMAP4_SSL:
        return imaplib.IMAP4_SSL(self.sender.imap_host, self.sender.imap_port, timeout=20, ssl_context=tls_context())

    def _smtp(self) -> Any:
        context = tls_context()
        if self.sender.smtp_port == 465:
            return smtplib.SMTP_SSL(self.sender.smtp_host, 465, timeout=20, context=context)
        smtp = smtplib.SMTP(self.sender.smtp_host, self.sender.smtp_port, timeout=20)
        smtp.starttls(context=context)
        return smtp

    def test(self) -> str:
        """Log in to IMAP and SMTP and list the folders (to find the Sent folder's name)."""
        password = self._password()
        with self._imap() as imap:
            imap.login(self.sender.address, password)
            _, folders = imap.list()
        with self._smtp() as smtp:
            smtp.login(self.sender.address, password)
        return "\n".join(f.decode(errors="replace") if isinstance(f, bytes) else str(f) for f in folders or [])

    async def send(self, to: str, subject: str, body: str, *, in_reply_to: str = "") -> str:
        """Send one email and save a copy to the Sent folder. Returns its Message-ID."""
        message = EmailMessage()
        message["From"] = formataddr((self.sender.name, self.sender.address))
        message["To"] = to
        message["Subject"] = subject
        message["Message-ID"] = make_msgid(domain=domain_of(self.sender.address))
        message["Date"] = email.utils.format_datetime(now())
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
            message["References"] = in_reply_to
        message.set_content(body)
        await asyncio.to_thread(self._send, message)
        return str(message["Message-ID"])

    def _send(self, message: EmailMessage) -> None:
        password = self._password()
        with self._smtp() as smtp:
            smtp.login(self.sender.address, password)
            smtp.send_message(message)
        try:  # a copy in Sent, so Joe sees the thread in the mail app; the email has gone either way
            with self._imap() as imap:
                imap.login(self.sender.address, password)
                imap.append(
                    self.sender.sent_folder, r"(\Seen)", imaplib.Time2Internaldate(time.time()), message.as_bytes()
                )
        except (imaplib.IMAP4.error, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.warning("mentions.sent_copy_failed", folder=self.sender.sent_folder, error=error)

    async def recent(self, days: int) -> list[dict[str, Any]]:
        """Messages in the inbox from the last `days`, left unread."""
        return await asyncio.to_thread(self._recent, days)

    def _recent(self, days: int) -> list[dict[str, Any]]:
        password = self._password()
        since = now() - timedelta(days=days)
        found: list[dict[str, Any]] = []
        with self._imap() as imap:
            imap.login(self.sender.address, password)
            imap.select("INBOX", readonly=True)
            status, data = imap.search(None, "SINCE", (since - timedelta(days=1)).strftime("%d-%b-%Y"))
            if status != "OK" or not data or not data[0]:
                return []
            for msg_id in data[0].split():
                status, parts = imap.fetch(msg_id, "(BODY.PEEK[])")
                if status != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                message = email.message_from_bytes(parts[0][1], policy=email.policy.default)
                try:
                    received = parsedate_to_datetime(str(message.get("Date", "")))
                except (TypeError, ValueError):
                    continue
                if received.tzinfo is None:
                    received = received.replace(tzinfo=UTC)
                if received < since:
                    continue
                from_addr = parseaddr(str(message.get("From", "")))[1].lower()
                found.append(
                    {
                        "message_id": str(message.get("Message-ID", "")).strip(),
                        "in_reply_to": str(message.get("In-Reply-To", "")).strip(),
                        "references": str(message.get("References", "")).split(),
                        "from_addr": from_addr,
                        "from_domain": domain_of(from_addr),
                        "subject": str(message.get("Subject", ""))[:300],
                        "date": received.astimezone(UTC),
                        "text": _mail_text(message),
                    }
                )
        return found
