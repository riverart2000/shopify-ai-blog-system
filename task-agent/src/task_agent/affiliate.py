"""Affiliate links: Joe's referral links, promoted on a schedule (tasks/affiliate.py).

Here: the settings file (config/affiliate.json; nothing about this feature is set in code), the notebook in the
Task Agent database (one row per link, its notes, every post and listing, referral counts, the outside places),
the one-ad-per-profile-per-day ceiling, when a link runs next, and the agent's own mailbox.

The mailbox is read-only: it has no sending details at all. Its password lives in the Keychain (`affiliate:imap`),
never in the DB, prompts or logs.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from task_agent.config import ROOT
from task_agent.db import JobStore, iso, now
from task_agent.event_types import EMAIL, describe_imap_error, fetch_recent, imap_login
from task_agent.keychain import get_secret, has_secret, set_secret

MAILBOX_SECRET = "affiliate:imap"
MAILBOX_SETTING = "affiliate_mailbox"  # a key in agent_settings (not one of the worker's own settings)
MAILBOX_FIELDS = ("address", "imap_host", "imap_port", "imap_username")

LINK_STATUSES = ("active", "paused", "ended")
NOTE_KINDS = ("learned", "ideas", "next", "notice")
ACTION_KINDS = ("post", "listing")
ACTION_STATUSES = (
    "scheduled", "published", "failed", "dropped", "posted", "already_listed", "skipped", "needs_you",
)  # fmt: skip
COUNTED = ("scheduled", "published")  # posts that went out or are due to (the ceiling counts more: see `taken`)
ACTION_FIELDS = {
    "channel_id", "place_id", "angle", "format", "tone", "text", "link_in", "scheduled_for", "status", "note",
    "post_id", "result_url", "metrics",
}  # fmt: skip
PLACE_FIELDS = {"name", "rules", "has_account", "last_used"}


class AffiliateError(ValueError):
    """Shown to the user as-is."""


# ── the settings file ───────────────────────────────────────────────────────


class RunLimits(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    max_steps: int = Field(ge=1)
    max_minutes: int = Field(ge=1)


class AffiliateConfig(BaseModel):
    """config/affiliate.json. Every key is required: there are no built-in values."""

    model_config = ConfigDict(strict=True, extra="forbid")

    brand_store_id: str = Field(min_length=1)  # the Social Engine brand whose profiles carry the posts
    frequencies: dict[str, int] = Field(min_length=1)  # "how often" choice -> days between runs
    default_frequency: str  # the "how often" a link gets when none is chosen: one of `frequencies`
    run_hour: int = Field(ge=0, le=23)  # store time
    check_seconds: int = Field(ge=1)  # how often the worker looks for links that are due
    ceiling_per_profile_per_day: int = Field(ge=0)  # affiliate posts on one profile in one day, every link together
    max_new_signups_per_run: int = Field(ge=0)
    notebook_chars: int = Field(ge=1)  # how much of the notebook the first prompt may hold
    recent_actions: int = Field(ge=1)
    ad_labels: dict[str, str]  # per network, plus "default"
    ad_label_position: Literal["start", "end"]
    excluded_providers: list[str]  # networks never offered
    unticked_providers: list[str]  # offered, but not ticked to begin with
    planner: RunLimits
    poster: RunLimits
    engine_timeout_seconds: int = Field(ge=1)
    post_numbers: list[str] = Field(min_length=1)  # the numbers kept for a post, as the Social Engine names them
    signup_name: str = Field(min_length=1)  # the real name an outside site is given when the agent signs up
    inbox_minutes: int = Field(ge=1)  # how far back check_inbox looks in the agent's mailbox
    inbox_messages: int = Field(ge=1)  # the most messages it reads there at once

    @model_validator(mode="after")
    def _check(self) -> AffiliateConfig:
        if any(days < 1 for days in self.frequencies.values()):
            raise ValueError("frequencies: each one needs a number of days, 1 or more")
        if self.default_frequency not in self.frequencies:
            raise ValueError(f"default_frequency: must be one of {', '.join(self.frequencies)}")
        if not self.ad_labels.get("default", "").strip():
            raise ValueError('ad_labels: needs a "default" label')
        return self


def load_config(path: Path | None = None) -> AffiliateConfig:
    path = path or ROOT / "config" / "affiliate.json"
    try:
        text = path.read_text()
    except OSError as exc:
        raise AffiliateError(f"The affiliate settings file {path} can't be read ({type(exc).__name__}).") from exc
    try:
        return AffiliateConfig.model_validate_json(text)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" if error["loc"] else error["msg"]
            for error in exc.errors()
        )
        raise AffiliateError(f"The affiliate settings file {path} needs fixing: {problems}") from exc


def normalize_link(url: str) -> str:
    """One spelling per link: scheme and host in lower case, no trailing slash, the query string kept as it is."""
    parts = urlsplit((url or "").strip())
    user, at, host = parts.netloc.rpartition("@")
    netloc, path = user + at + host.lower(), parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, parts.fragment))


def link_target(url: str) -> tuple[str, str]:
    """Where a link leads, however it is spelled: its host (no `www.`) and path (no trailing slash). The scheme,
    query and fragment don't count, so no other spelling of a referral link gets past the never-open check."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
    return host, unquote(parts.path).rstrip("/").lower()


def link_urls(store: JobStore) -> list[str]:
    """Every link of Joe's, whatever its status: the addresses an agent must never open."""
    with store._connect() as db:
        return [r["link"] for r in db.execute("SELECT link FROM affiliate_links ORDER BY id")]


# ── the notebook ────────────────────────────────────────────────────────────

_LINK_SELECT = """
SELECT l.*,
       (SELECT COUNT(*) FROM affiliate_actions a
         WHERE a.link_id = l.id AND a.kind = 'post' AND a.status IN ('scheduled', 'published')) AS posts,
       (SELECT COUNT(*) FROM affiliate_actions a
         WHERE a.link_id = l.id AND a.kind = 'listing' AND a.status IN ('posted', 'already_listed')) AS listings,
       (SELECT referrals FROM affiliate_results r
         WHERE r.link_id = l.id AND r.referrals IS NOT NULL ORDER BY r.day DESC LIMIT 1) AS referrals,
       (SELECT paid_referrals FROM affiliate_results r
         WHERE r.link_id = l.id AND r.paid_referrals IS NOT NULL ORDER BY r.day DESC LIMIT 1) AS paid_referrals
  FROM affiliate_links l
"""
_ACTION_SELECT = """
SELECT a.*, p.name AS place_name, p.url AS place_url
  FROM affiliate_actions a LEFT JOIN affiliate_places p ON p.id = a.place_id
"""


class AffiliateStore:
    def __init__(self, store: JobStore, config: AffiliateConfig, tz: ZoneInfo) -> None:
        self.store = store
        self.config = config
        self.tz = tz

    # links ---------------------------------------------------------------------

    def upsert_link(
        self,
        link: str,
        *,
        about: str = "",
        my_experience: str = "",
        how_often: str,
        profiles: list[str],
        update: bool = True,
    ) -> dict[str, Any]:
        """The link's row, made if it is new. `update=False` (a scheduled run) leaves an existing row alone;
        `update=True` (Joe queued it) takes the new details and makes a paused or ended link active again."""
        link = link.strip()
        parts = urlsplit(link)
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise AffiliateError("The link must be a full web address starting with https://")
        existing = self.find_link(link)
        if existing and not update:
            return existing
        self._check_how_often(how_often)
        profiles = list(dict.fromkeys(p.strip() for p in profiles if p.strip()))
        stamp = iso(now())
        # The run that is saving the link is today's, so the schedule next looks at it tomorrow morning;
        # finish_run then sets the real date.
        next_run = iso(self._run_at(datetime.now(self.tz).date() + timedelta(days=1)))
        values = (link, about.strip(), my_experience.strip(), how_often, json.dumps(profiles), next_run, stamp)
        with self.store._connect() as db:
            if existing:
                db.execute(
                    """UPDATE affiliate_links SET link = ?, about = ?, my_experience = ?, how_often = ?,
                              profiles_json = ?, next_run = ?, updated_at = ?, status = 'active', status_reason = ''
                        WHERE id = ?""",
                    (*values, existing["id"]),
                )
                link_id = existing["id"]
            else:
                link_id = db.execute(
                    """INSERT INTO affiliate_links (link, about, my_experience, how_often, profiles_json, next_run,
                           updated_at, created_at, link_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*values, stamp, normalize_link(link)),
                ).lastrowid
        return self.get_link(link_id)

    def get_link(self, link_id: int) -> dict[str, Any]:
        with self.store._connect() as db:
            row = db.execute(_LINK_SELECT + " WHERE l.id = ?", (link_id,)).fetchone()
        if row is None:
            raise LookupError(f"No affiliate link {link_id}.")
        return _link_view(row)

    def find_link(self, url: str) -> dict[str, Any] | None:
        with self.store._connect() as db:
            row = db.execute(_LINK_SELECT + " WHERE l.link_key = ?", (normalize_link(url),)).fetchone()
        return _link_view(row) if row else None

    def list_links(self) -> list[dict[str, Any]]:
        with self.store._connect() as db:
            rows = db.execute(_LINK_SELECT + " ORDER BY l.id").fetchall()
        return [_link_view(r) for r in rows]

    def set_status(self, link_id: int, status: str, reason: str = "") -> None:
        if status not in LINK_STATUSES:
            raise AffiliateError(f"A link is {', '.join(LINK_STATUSES[:-1])} or {LINK_STATUSES[-1]}, not '{status}'.")
        self._update_link(link_id, status=status, status_reason=reason.strip())

    def set_how_often(self, link_id: int, how_often: str) -> None:
        """A link that has run is re-timed from its last run, so the new choice counts from now, not after the old
        wait."""
        self._check_how_often(how_often)
        last = self.get_link(link_id)["last_run"]
        retime = {"next_run": iso(self.next_run(how_often, date.fromisoformat(self._local_day(last))))} if last else {}
        self._update_link(link_id, how_often=how_often, **retime)

    def save_brief(self, link_id: int, brief: dict, programme: str) -> None:
        self._update_link(link_id, brief_json=json.dumps(brief), programme=programme.strip())

    def save_offer_text(self, link_id: int, text: str) -> None:
        self._update_link(link_id, offer_text=text)

    def _update_link(self, link_id: int, **columns: Any) -> None:
        sets = ", ".join(f"{name} = ?" for name in columns)
        with self.store._connect() as db:
            changed = db.execute(
                f"UPDATE affiliate_links SET {sets}, updated_at = ? WHERE id = ?",  # noqa: S608 (fixed names)
                (*columns.values(), iso(now()), link_id),
            ).rowcount
        if not changed:
            raise LookupError(f"No affiliate link {link_id}.")

    def _check_how_often(self, how_often: str) -> None:
        if how_often not in self.config.frequencies:
            choices = ", ".join(self.config.frequencies)
            raise AffiliateError(f"'{how_often}' isn't one of the choices for how often ({choices}).")

    # notes ---------------------------------------------------------------------

    def add_note(self, link_id: int, job_id: int | None, kind: str, text: str) -> int:
        """Returns the note's id, or 0 when `text` is blank (nothing is stored)."""
        if kind not in NOTE_KINDS:
            raise AffiliateError(f"Unknown kind of note '{kind}'.")
        if not text.strip():
            return 0
        with self.store._connect() as db:
            return db.execute(
                "INSERT INTO affiliate_notes (link_id, job_id, kind, text, created_at) VALUES (?, ?, ?, ?, ?)",
                (link_id, job_id, kind, text.strip(), iso(now())),
            ).lastrowid

    def notes(self, link_id: int, kind: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """Oldest first. With `limit`, the newest that many."""
        where, args = "link_id = ?", [link_id]
        if kind:
            where, args = where + " AND kind = ?", [*args, kind]
        return self._newest("SELECT * FROM affiliate_notes WHERE " + where, args, limit)

    def unsent_notices(self) -> list[dict[str, Any]]:
        """Things Joe should be told (a link ended or was paused), each with its link and programme."""
        with self.store._connect() as db:
            rows = db.execute(
                """SELECT n.*, l.link, l.programme FROM affiliate_notes n JOIN affiliate_links l ON l.id = n.link_id
                    WHERE n.kind = 'notice' AND n.sent_at IS NULL ORDER BY n.id"""
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_notice_sent(self, note_id: int) -> None:
        with self.store._connect() as db:
            db.execute("UPDATE affiliate_notes SET sent_at = ? WHERE id = ?", (iso(now()), note_id))

    # actions: every post and listing -------------------------------------------

    def add_action(
        self,
        link_id: int,
        job_id: int | None,
        *,
        kind: str,
        channel_id: str = "",
        place_id: int | None = None,
        angle: str = "",
        format: str = "",
        tone: str = "",
        text: str = "",
        link_in: str = "",
        scheduled_for: date | None = None,
        status: str,
        note: str = "",
        post_id: str = "",
    ) -> int:
        """`job_id` is the run (the promote_link job) that planned it."""
        if kind not in ACTION_KINDS:
            raise AffiliateError(f"Unknown kind of action '{kind}'.")
        _check_action_status(status)
        stamp = iso(now())
        with self.store._connect() as db:
            return db.execute(
                """INSERT INTO affiliate_actions (link_id, job_id, kind, channel_id, place_id, angle, format, tone,
                       text, link_in, scheduled_for, status, note, post_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (link_id, job_id, kind, channel_id, place_id, angle, format, tone, text, link_in,
                 scheduled_for.isoformat() if scheduled_for else None, status, note, post_id, stamp, stamp),
            ).lastrowid  # fmt: skip

    def update_action(self, action_id: int, **fields: Any) -> None:
        """Change any of ACTION_FIELDS. `metrics` is the post's numbers as the Social Engine gives them."""
        if unknown := set(fields) - ACTION_FIELDS:
            raise AffiliateError(f"An action has no {', '.join(sorted(unknown))}.")
        if "status" in fields:
            _check_action_status(fields["status"])
        if isinstance(fields.get("scheduled_for"), date):
            fields["scheduled_for"] = fields["scheduled_for"].isoformat()
        if "metrics" in fields:
            fields["metrics_json"] = json.dumps(fields.pop("metrics"))
        if not fields:
            return
        sets = ", ".join(f"{name} = ?" for name in fields)
        with self.store._connect() as db:
            db.execute(
                f"UPDATE affiliate_actions SET {sets}, updated_at = ? WHERE id = ?",  # noqa: S608 (fixed names)
                (*fields.values(), iso(now()), action_id),
            )

    def actions(self, link_id: int, limit: int | None = None) -> list[dict[str, Any]]:
        """Oldest first. With `limit`, the newest that many."""
        rows = self._newest(_ACTION_SELECT + " WHERE a.link_id = ?", [link_id], limit, "a.id")
        return [_action_view(r) for r in rows]

    def open_post_actions(self, link_id: int) -> list[dict[str, Any]]:
        """Posts handed to the Social Engine that hadn't gone out when last looked at."""
        return [a for a in self.actions(link_id) if a["kind"] == "post" and a["status"] == "scheduled"]

    def has_actions(self, job_id: int) -> bool:
        with self.store._connect() as db:
            return bool(db.execute("SELECT 1 FROM affiliate_actions WHERE job_id = ?", (job_id,)).fetchone())

    def action_for_child(self, job_id: int) -> dict[str, Any] | None:
        """The listing a place job (promote_link_post) is working on: the `action_id` in that job's payload."""
        with self.store._connect() as db:
            job = db.execute("SELECT payload FROM agent_jobs WHERE id = ?", (job_id,)).fetchone()
            action_id = json.loads(job["payload"] or "{}").get("action_id") if job else None
            row = db.execute(_ACTION_SELECT + " WHERE a.id = ?", (action_id,)).fetchone() if action_id else None
        return _action_view(dict(row)) if row else None

    # results and places --------------------------------------------------------

    def add_result(self, link_id: int, day: date, referrals: int | None, paid_referrals: int | None) -> None:
        """The counts read from the programme's dashboard on `day` (one row per link and day)."""
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO affiliate_results (link_id, day, referrals, paid_referrals, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (link_id, day) DO UPDATE SET
                       referrals = COALESCE(excluded.referrals, referrals),
                       paid_referrals = COALESCE(excluded.paid_referrals, paid_referrals),
                       updated_at = excluded.updated_at""",
                (link_id, day.isoformat(), referrals, paid_referrals, iso(now())),
            )

    def results(self, link_id: int) -> list[dict[str, Any]]:
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT day, referrals, paid_referrals FROM affiliate_results WHERE link_id = ? ORDER BY day",
                (link_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_place(self, url: str, name: str, rules: str) -> dict[str, Any]:
        """An outside site, found by its address. A blank name or rules keeps what is saved."""
        url, stamp = normalize_link(url), iso(now())
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO affiliate_places (url, name, rules, created_at, updated_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (url) DO UPDATE SET
                       name = CASE WHEN excluded.name = '' THEN name ELSE excluded.name END,
                       rules = CASE WHEN excluded.rules = '' THEN rules ELSE excluded.rules END,
                       updated_at = excluded.updated_at""",
                (url, name.strip(), rules.strip(), stamp, stamp),
            )
            row = db.execute("SELECT * FROM affiliate_places WHERE url = ?", (url,)).fetchone()
        return _place_view(row)

    def update_place(self, place_id: int, **fields: Any) -> None:
        if unknown := set(fields) - PLACE_FIELDS:
            raise AffiliateError(f"A place has no {', '.join(sorted(unknown))}.")
        if "has_account" in fields:
            fields["has_account"] = int(bool(fields["has_account"]))
        if isinstance(fields.get("last_used"), datetime):
            fields["last_used"] = iso(fields["last_used"])
        if not fields:
            return
        sets = ", ".join(f"{name} = ?" for name in fields)
        with self.store._connect() as db:
            db.execute(
                f"UPDATE affiliate_places SET {sets}, updated_at = ? WHERE id = ?",  # noqa: S608 (fixed names)
                (*fields.values(), iso(now()), place_id),
            )

    def places(self) -> list[dict[str, Any]]:
        with self.store._connect() as db:
            rows = db.execute("SELECT * FROM affiliate_places ORDER BY name COLLATE NOCASE, url").fetchall()
        return [_place_view(r) for r in rows]

    # the ceiling ---------------------------------------------------------------

    def taken(self, day: date) -> dict[str, int]:
        """Affiliate posts per profile on that local day, every link together. Every post counts except a dropped
        one (refused before it existed): the Social Engine may still publish a failed one that day. A post with no
        date counts on the day it was recorded."""
        with self.store._connect() as db:
            rows = db.execute(
                """SELECT channel_id, scheduled_for, created_at FROM affiliate_actions
                    WHERE kind = 'post' AND channel_id != '' AND status != 'dropped'"""
            ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            on = row["scheduled_for"] or self._local_day(row["created_at"])
            if on == day.isoformat():
                counts[row["channel_id"]] = counts.get(row["channel_id"], 0) + 1
        return counts

    def free_profiles(self, link: dict[str, Any], day: date) -> list[str]:
        """The link's ticked profiles that can still take an affiliate post on `day`."""
        taken = self.taken(day)
        return [p for p in link["profiles"] if taken.get(p, 0) < self.config.ceiling_per_profile_per_day]

    # the schedule --------------------------------------------------------------

    def next_run(self, how_often: str, after: date) -> datetime:
        """The run after one on `after`: `run_hour` store time, that choice's number of days on (as a UTC time)."""
        self._check_how_often(how_often)
        return self._run_at(after + timedelta(days=self.config.frequencies[how_often]))

    def finish_run(self, link_id: int, *, ok: bool, today: date) -> None:
        """A run that worked sets the next one by the link's "how often"; one that didn't tries again tomorrow."""
        link = self.get_link(link_id)
        if ok:
            self._update_link(link_id, next_run=iso(self.next_run(link["how_often"], today)), last_run=iso(now()))
        else:
            self._update_link(link_id, next_run=iso(self._run_at(today + timedelta(days=1))))

    def due_links(self, now: datetime) -> list[dict[str, Any]]:
        """Active links whose next run has come: never run first, then the one that has waited longest."""
        with self.store._connect() as db:
            rows = db.execute(
                _LINK_SELECT
                + """ WHERE l.status = 'active' AND l.next_run IS NOT NULL AND l.next_run <= ?
                      ORDER BY l.last_run IS NOT NULL, l.last_run, l.id""",
                (iso(now),),
            ).fetchall()
        return [_link_view(r) for r in rows]

    def _run_at(self, day: date) -> datetime:
        return datetime.combine(day, time(self.config.run_hour), self.tz).astimezone(UTC)

    def _local_day(self, stamp: str) -> str:
        return datetime.fromisoformat(stamp).astimezone(self.tz).date().isoformat()

    # the Monday review ---------------------------------------------------------

    def weekly_summary(self, since: datetime) -> str:
        """Plain text for Telegram ("" when there are no links): per link what went out since `since`, the best
        post by its numbers, new sign-ups, and anything paused, ended or waiting for Joe."""
        blocks = [self._link_summary(link, since) for link in self.list_links()]
        return "\n\n".join(["Affiliate links this week", *blocks]) if blocks else ""

    def _link_summary(self, link: dict[str, Any], since: datetime) -> str:
        lines = [link["programme"] or link["link"]]
        if link["status"] != "active":
            reason = f": {link['status_reason']}" if link["status_reason"] else ""
            lines.append(f"{link['status'].capitalize()}{reason}")
        actions = self.actions(link["id"])
        recent = [a for a in actions if a["created_at"] >= iso(since)]
        posts = [a for a in recent if a["kind"] == "post" and a["status"] in COUNTED]
        listings = [a for a in recent if a["kind"] == "listing" and a["status"] == "posted"]
        went = [_count(len(found), noun) for found, noun in ((posts, "post"), (listings, "new listing")) if found]
        lines.append(f"Went out: {', '.join(went)}." if went else "Nothing went out.")
        best = max(posts, key=_score, default=None)
        if best and _score(best):
            lines.append(f'Best post ({_numbers(best)}): "{_short(best["text"])}"')
        lines.append(self._signups(link["id"], since))
        for action in actions:
            if action["status"] == "needs_you":
                where = action["place_name"] or action["place_url"] or "a post"
                lines.append(f"Waiting for you: {where}" + (f" ({action['note']})" if action["note"] else ""))
        return "\n".join(lines)

    def _signups(self, link_id: int, since: datetime) -> str:
        known = [r for r in self.results(link_id) if r["referrals"] is not None]
        if not known:
            return "Sign-ups: not known."
        total = known[-1]["referrals"]
        before = [r for r in known if r["day"] < since.astimezone(self.tz).date().isoformat()]
        if not before:
            return f"Sign-ups: {total} so far."
        return f"{_count(total - before[-1]['referrals'], 'new sign-up')} this week ({total} in all)."

    def _newest(self, select: str, args: list[Any], limit: int | None, column: str = "id") -> list[dict[str, Any]]:
        sql = f"{select} ORDER BY {column} DESC" + (" LIMIT ?" if limit is not None else "")
        with self.store._connect() as db:
            rows = db.execute(sql, [*args, limit] if limit is not None else args).fetchall()
        return [dict(r) for r in reversed(rows)]


def _check_action_status(status: str) -> None:
    if status not in ACTION_STATUSES:
        raise AffiliateError(f"Unknown action status '{status}'.")


def _link_view(row: Any) -> dict[str, Any]:
    data = dict(row)
    data.pop("link_key")
    data["profiles"] = json.loads(data.pop("profiles_json") or "[]")
    brief = data.pop("brief_json")
    data["brief"] = json.loads(brief) if brief else None
    return data


def _action_view(data: dict[str, Any]) -> dict[str, Any]:
    metrics = data.pop("metrics_json")
    data["metrics"] = json.loads(metrics) if metrics else None
    return data


def _place_view(row: Any) -> dict[str, Any]:
    return {**dict(row), "has_account": bool(row["has_account"])}


def _metric_totals(action: dict[str, Any]) -> dict[str, float]:
    """A post's numbers by name. The Social Engine gives one row of numbers per place the post went to."""
    metrics = action["metrics"] or []
    totals: dict[str, float] = {}
    for row in metrics if isinstance(metrics, list) else [metrics]:
        for name, value in row.items() if isinstance(row, dict) else ():
            if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
                totals[name] = totals.get(name, 0) + value
    return totals


def _score(action: dict[str, Any]) -> float:
    return sum(_metric_totals(action).values())


def _numbers(action: dict[str, Any]) -> str:
    return ", ".join(f"{value:g} {name}" for name, value in _metric_totals(action).items())


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _short(text: str, chars: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= chars else text[: chars - 1] + "…"


# ── the agent's mailbox ─────────────────────────────────────────────────────


class AffiliateMailbox:
    """The mailbox affiliate sign-ups use. Read over IMAP only: there is nothing here to send with."""

    def __init__(self, store: JobStore) -> None:
        self.store = store

    def get(self) -> dict[str, Any]:
        saved = self.store.setting_overrides().get(MAILBOX_SETTING) or {}
        return {
            "address": saved.get("address", ""),
            "imap_host": saved.get("imap_host", ""),
            "imap_port": saved.get("imap_port"),
            "imap_username": saved.get("imap_username", ""),
            "has_password": has_secret(MAILBOX_SECRET),
        }

    def save(self, values: dict, password: str = "") -> dict[str, Any]:
        """`password` "" keeps the saved one."""
        clean = {name: str(values.get(name) or "").strip() for name in MAILBOX_FIELDS}
        if not EMAIL.fullmatch(clean["address"]):
            raise AffiliateError("That email address doesn't look right.")
        if not clean["imap_host"]:
            raise AffiliateError("Fill in the IMAP host, e.g. imap.example.com.")
        try:
            port = int(clean["imap_port"])
        except ValueError as exc:
            raise AffiliateError("The IMAP port must be a number, usually 993.") from exc
        if not 0 < port < 65536:
            raise AffiliateError("The IMAP port must be a number, usually 993.")
        self.store.save_setting_overrides({MAILBOX_SETTING: {**clean, "imap_port": port}})
        if password:
            set_secret(MAILBOX_SECRET, password)
        return self.get()

    def ready(self) -> bool:
        box = self.get()
        return bool(box["address"] and box["imap_host"] and box["imap_port"] and box["has_password"])

    async def test(self) -> None:
        """Log in to the mailbox, then log out. Reads nothing. Raises AffiliateError saying what is wrong."""
        if not self.ready():
            raise AffiliateError("Fill in the address, IMAP host, port and password first.")
        try:
            await asyncio.to_thread(imap_login, self._imap(), get_secret(MAILBOX_SECRET) or "")
        except Exception as exc:
            raise AffiliateError(describe_imap_error(exc)) from exc

    async def recent(self, minutes: int, limit: int) -> list[dict[str, Any]]:
        """The newest `limit` messages from the last `minutes` (left unread). Both are settings: `inbox_minutes`
        and `inbox_messages` in the settings file."""
        if not self.ready():
            raise AffiliateError("The affiliate mailbox isn't set up (Task Agent Settings → Affiliate mailbox).")
        return await asyncio.to_thread(fetch_recent, self._imap(), get_secret(MAILBOX_SECRET) or "", minutes, limit)

    def _imap(self) -> dict[str, Any]:
        """The mailbox in the shape event_types' IMAP functions read."""
        box = self.get()
        return {**box, "email": box["address"]}
