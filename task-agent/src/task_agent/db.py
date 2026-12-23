"""SQLite store: jobs, steps, templates, site logins, email account, settings, worker state.

One file (WAL mode) shared by the worker and its API, which run in the same process.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# "waiting_approval" is never set any more (the approvals queue was removed); it stays a known status because the
# admin app still lists it and the table's CHECK allows it.
JOB_STATUSES = ("queued", "running", "waiting_approval", "done", "failed", "cancelled")

JOBS_TABLE = """
CREATE TABLE IF NOT EXISTS agent_jobs (
    id               INTEGER PRIMARY KEY,
    type             TEXT NOT NULL,
    title            TEXT NOT NULL,
    payload          TEXT NOT NULL DEFAULT '{}',
    tools_allowed    TEXT NOT NULL DEFAULT '[]',
    priority         INTEGER NOT NULL DEFAULT 0,
    run_at           TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'waiting_approval', 'done', 'failed', 'cancelled')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    idempotency_key  TEXT UNIQUE,
    checkpoint       TEXT,          -- saved message history, so a crashed job resumes instead of restarting
    result           TEXT,
    error            TEXT,
    created_by       TEXT NOT NULL DEFAULT 'cli',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT,
    pinned           INTEGER NOT NULL DEFAULT 0,
    daily_at         TEXT,
    daily_last       TEXT,
    template_key     TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    parent_id        INTEGER,       -- a promotion's per-place jobs point at the promotion job
    template_values  TEXT           -- what the task was created with (JSON), so it can be cloned
);
"""

TARGETS_TABLE = """
CREATE TABLE IF NOT EXISTS promotion_targets (
    id            INTEGER PRIMARY KEY,
    promotion_id  INTEGER NOT NULL REFERENCES agent_jobs (id),
    kind          TEXT NOT NULL CHECK (kind IN ('listing', 'group', 'forum', 'outreach', 'page', 'own_social')),
    name          TEXT NOT NULL,
    url           TEXT NOT NULL DEFAULT '',
    why           TEXT NOT NULL DEFAULT '',
    account       TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT 'found' CHECK (source IN ('found', 'reused', 'own')),
    status        TEXT NOT NULL DEFAULT 'planned'
                  CHECK (status IN ('planned', 'queued', 'working', 'posted', 'already_listed', 'needs_you',
                                    'skipped', 'failed')),
    job_id        INTEGER,
    scheduled_at  TEXT,
    result_url    TEXT,
    note          TEXT,
    asks          INTEGER NOT NULL DEFAULT 0,
    need_site     TEXT,
    need_url      TEXT,
    need_reason   TEXT,
    need_until    TEXT,
    data          TEXT,          -- extra JSON, e.g. the Social Autopilot channel ids
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""

SCHEMA = (
    JOBS_TABLE
    + """
CREATE INDEX IF NOT EXISTS idx_agent_jobs_ready ON agent_jobs (status, run_at, priority);

"""
    + TARGETS_TABLE
    + """CREATE INDEX IF NOT EXISTS idx_promotion_targets ON promotion_targets (promotion_id);
CREATE INDEX IF NOT EXISTS idx_promotion_targets_job ON promotion_targets (job_id);

CREATE TABLE IF NOT EXISTS agent_steps (
    id              INTEGER PRIMARY KEY,
    job_id          INTEGER NOT NULL REFERENCES agent_jobs (id),
    n               INTEGER NOT NULL,
    tool            TEXT NOT NULL,
    args            TEXT,
    result_summary  TEXT,
    screenshot_path TEXT,
    tokens          INTEGER,
    duration_ms     INTEGER,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_steps_job ON agent_steps (job_id, n);

CREATE TABLE IF NOT EXISTS site_profiles (
    site             TEXT PRIMARY KEY,
    profile_dir      TEXT NOT NULL,
    last_login_ok_at TEXT,
    notes            TEXT
);

CREATE TABLE IF NOT EXISTS task_templates (
    key          TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    task_type    TEXT NOT NULL,
    prompt       TEXT NOT NULL,
    defaults     TEXT NOT NULL DEFAULT '{}',
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_account (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    username          TEXT NOT NULL DEFAULT '',
    from_name         TEXT NOT NULL DEFAULT '',
    imap_host         TEXT NOT NULL DEFAULT '',
    imap_port         INTEGER NOT NULL DEFAULT 993,
    smtp_host         TEXT NOT NULL DEFAULT '',
    smtp_port         INTEGER NOT NULL DEFAULT 587,
    last_test_at      TEXT,
    last_test_ok      INTEGER,
    last_test_message TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_types (
    key               TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    email             TEXT NOT NULL DEFAULT '',
    imap_host         TEXT NOT NULL DEFAULT '',
    imap_port         INTEGER NOT NULL DEFAULT 993,
    imap_username     TEXT NOT NULL DEFAULT '',
    facebook_page     TEXT NOT NULL DEFAULT '',
    linkedin_page     TEXT NOT NULL DEFAULT '',
    tag_handles       TEXT NOT NULL DEFAULT '',
    audience          TEXT NOT NULL DEFAULT '',
    enabled           INTEGER NOT NULL DEFAULT 1,
    last_test_at      TEXT,
    last_test_ok      INTEGER,
    last_test_message TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Affiliate links and their notebook (task_agent.affiliate).
CREATE TABLE IF NOT EXISTS affiliate_links (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    link          TEXT NOT NULL,          -- as Joe typed it: this is what gets posted
    link_key      TEXT NOT NULL UNIQUE,   -- normalize_link(link): the same link typed two ways is one row
    programme     TEXT NOT NULL DEFAULT '',
    about         TEXT NOT NULL DEFAULT '',
    my_experience TEXT NOT NULL DEFAULT '',
    how_often     TEXT NOT NULL,
    profiles_json TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'ended')),
    status_reason TEXT NOT NULL DEFAULT '',
    brief_json    TEXT,
    offer_text    TEXT NOT NULL DEFAULT '',
    last_run      TEXT,
    next_run      TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS affiliate_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id    INTEGER NOT NULL REFERENCES affiliate_links (id),
    job_id     INTEGER,
    kind       TEXT NOT NULL,       -- learned | ideas | next | notice
    text       TEXT NOT NULL,
    sent_at    TEXT,                -- a notice: when Joe was told
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_affiliate_notes ON affiliate_notes (link_id, kind);

CREATE TABLE IF NOT EXISTS affiliate_places (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    url         TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL DEFAULT '',
    rules       TEXT NOT NULL DEFAULT '',
    has_account INTEGER NOT NULL DEFAULT 0,
    last_used   TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS affiliate_actions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id       INTEGER NOT NULL REFERENCES affiliate_links (id),
    job_id        INTEGER,             -- the run (promote_link job) that planned it
    kind          TEXT NOT NULL,       -- post | listing
    channel_id    TEXT NOT NULL DEFAULT '',
    place_id      INTEGER REFERENCES affiliate_places (id),
    angle         TEXT NOT NULL DEFAULT '',
    format        TEXT NOT NULL DEFAULT '',
    tone          TEXT NOT NULL DEFAULT '',
    text          TEXT NOT NULL DEFAULT '',
    link_in       TEXT NOT NULL DEFAULT '',
    scheduled_for TEXT,                -- local day (YYYY-MM-DD)
    status        TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    post_id       TEXT NOT NULL DEFAULT '',
    result_url    TEXT NOT NULL DEFAULT '',
    metrics_json  TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_affiliate_actions ON affiliate_actions (link_id);
CREATE INDEX IF NOT EXISTS idx_affiliate_actions_job ON affiliate_actions (job_id);

CREATE TABLE IF NOT EXISTS affiliate_results (
    link_id        INTEGER NOT NULL REFERENCES affiliate_links (id),
    day            TEXT NOT NULL,
    referrals      INTEGER,
    paid_referrals INTEGER,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (link_id, day)
);

-- Every email the inbox assistant looked at and what was done (task_agent.inbox).
CREATE TABLE IF NOT EXISTS inbox_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox      TEXT NOT NULL,
    uid          TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    refs         TEXT NOT NULL DEFAULT '',
    from_name    TEXT NOT NULL DEFAULT '',
    from_address TEXT NOT NULL DEFAULT '',
    reply_to     TEXT NOT NULL DEFAULT '',
    subject      TEXT NOT NULL DEFAULT '',
    body         TEXT NOT NULL DEFAULT '',
    received_at  TEXT NOT NULL,
    category     TEXT NOT NULL DEFAULT '',
    summary      TEXT NOT NULL DEFAULT '',
    draft        TEXT NOT NULL DEFAULT '',
    voice        TEXT NOT NULL DEFAULT 'joe' CHECK (voice IN ('assistant', 'joe')),  -- whose sign-off it gets
    reason       TEXT NOT NULL DEFAULT '',  -- why it was held for Joe
    status       TEXT NOT NULL,
    sent_id      TEXT NOT NULL DEFAULT '',  -- Message-ID of our answer
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (mailbox, message_id)
);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox_messages (status);
CREATE TABLE IF NOT EXISTS inbox_checks (
    mailbox    TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    error      TEXT NOT NULL DEFAULT ''
);

-- The mentions engine's notebook (task_agent.mentions).
CREATE TABLE IF NOT EXISTS mention_pitches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          INTEGER NOT NULL,
    parent_id       INTEGER REFERENCES mention_pitches (id),  -- a follow-up's first email
    kind            TEXT NOT NULL DEFAULT 'pitch' CHECK (kind IN ('pitch', 'follow_up')),
    source          TEXT NOT NULL CHECK (source IN ('request', 'guide')),
    request_key     TEXT NOT NULL DEFAULT '',
    place_name      TEXT NOT NULL,
    place_url       TEXT NOT NULL,
    domain          TEXT NOT NULL,
    contact_email   TEXT NOT NULL DEFAULT '',
    answer_url      TEXT NOT NULL DEFAULT '',  -- the service's own answer page, when it takes no email
    market          TEXT NOT NULL CHECK (market IN ('GB', 'US')),
    products_json   TEXT NOT NULL DEFAULT '[]',
    subject         TEXT NOT NULL,
    draft           TEXT NOT NULL,             -- the model's text (or Joe's); code adds links and signature
    why             TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN
                    ('waiting', 'sending', 'sent', 'skipped', 'expired', 'replied', 'declined', 'live')),
    last_error      TEXT NOT NULL DEFAULT '',
    message_id      TEXT NOT NULL DEFAULT '',
    backlink_id     TEXT NOT NULL DEFAULT '',
    reply_kind      TEXT NOT NULL DEFAULT '',
    reply_summary   TEXT NOT NULL DEFAULT '',
    reply_suggested TEXT NOT NULL DEFAULT '',
    live_url        TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    decided_at      TEXT,
    sent_at         TEXT,
    replied_at      TEXT,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mention_pitches_status ON mention_pitches (status, created_at);
CREATE INDEX IF NOT EXISTS idx_mention_pitches_message ON mention_pitches (message_id);

CREATE TABLE IF NOT EXISTS mention_blocked (
    value      TEXT PRIMARY KEY,  -- an address or a whole domain that said no
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mention_seen (
    key        TEXT PRIMARY KEY,  -- a request or guide already looked at (e.g. "haro:<subject>", a URL)
    job_id     INTEGER NOT NULL,
    done       INTEGER NOT NULL DEFAULT 0,
    data       TEXT NOT NULL DEFAULT '{}',  -- what the finish hook needs about it (a reply's pitch and sender)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_state (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    last_seen_at      TEXT NOT NULL,
    current_job_id    INTEGER,
    current_job_title TEXT
);
"""
)

# Joe's event types, added once when the event_types table is first made (he can rename or remove them).
DEFAULT_EVENT_TYPES = (
    ("comedy", "Comedy"),
    ("bloomsbury-speakers", "Bloomsbury speakers"),
    ("biohacking", "Biohacking"),
    ("juggling", "Juggling"),
)

# Columns added to agent_jobs after the rebuild (ALTER TABLE is enough for these).
JOB_COLUMNS = {
    "parent_id": "INTEGER",
    "template_values": "TEXT",
    "pinned": "INTEGER NOT NULL DEFAULT 0",
    "daily_at": "TEXT",  # "09:00" in the store's time zone: a fresh copy of the task starts then, every day
    "daily_last": "TEXT",  # the last day that was done, "2026-12-23"
}

# Columns added to site_profiles after the first release.
SITE_PROFILE_COLUMNS = {
    "label": "TEXT NOT NULL DEFAULT ''",
    "login_url": "TEXT NOT NULL DEFAULT ''",
    "username": "TEXT NOT NULL DEFAULT ''",
    "created_at": "TEXT",
    "updated_at": "TEXT",
    "event_type": "TEXT NOT NULL DEFAULT ''",  # '' = shared by every event type (e.g. Facebook, LinkedIn)
}


def now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Job:
    id: int
    type: str
    title: str
    payload: dict[str, Any]
    tools_allowed: list[str]
    priority: int
    run_at: str
    status: str
    attempts: int
    idempotency_key: str | None
    checkpoint: str | None
    result: dict[str, Any] | None
    error: str | None
    created_by: str
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None
    template_key: str | None = None
    cancel_requested: bool = False
    parent_id: int | None = None
    template_values: dict[str, Any] | None = None
    pinned: bool = False
    daily_at: str | None = None
    daily_last: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        data = dict(row)
        data["payload"] = json.loads(data["payload"] or "{}")
        data["tools_allowed"] = json.loads(data["tools_allowed"] or "[]")
        data["result"] = json.loads(data["result"]) if data["result"] else None
        data["cancel_requested"] = bool(data.get("cancel_requested"))
        data["pinned"] = bool(data.get("pinned"))
        values = data.get("template_values")
        data["template_values"] = json.loads(values) if values else None
        return cls(**data)


class JobError(ValueError):
    """An action that doesn't fit the job's current state (shown to the user as-is)."""


class JobStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate_jobs_table()
        self._migrate_targets_table()
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            have_jobs = {r["name"] for r in db.execute("PRAGMA table_info(agent_jobs)")}
            if have_jobs:
                for column, ddl in JOB_COLUMNS.items():
                    if column not in have_jobs:
                        db.execute(f"ALTER TABLE agent_jobs ADD COLUMN {column} {ddl}")
            new_event_types = not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'event_types'"
            ).fetchone()
            db.executescript(SCHEMA)
            if new_event_types:
                stamp = iso(now())
                db.executemany(
                    "INSERT OR IGNORE INTO event_types (key, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    [(key, name, stamp, stamp) for key, name in DEFAULT_EVENT_TYPES],
                )
            have = {r["name"] for r in db.execute("PRAGMA table_info(site_profiles)")}
            for column, ddl in SITE_PROFILE_COLUMNS.items():
                if column not in have:
                    db.execute(f"ALTER TABLE site_profiles ADD COLUMN {column} {ddl}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:  # commits on success, rolls back on error
                yield db
        finally:
            db.close()

    def _migrate_jobs_table(self) -> None:
        """Rebuild agent_jobs from the first release (no 'cancelled' status, no template/cancel columns).

        SQLite can't change a CHECK constraint in place, so this follows its documented
        rebuild steps: copy into a new table, drop the old one, rename, with foreign keys off.
        """
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            row = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agent_jobs'").fetchone()
            if not row or "'cancelled'" in row["sql"]:
                return
            old_columns = [r["name"] for r in db.execute("PRAGMA table_info(agent_jobs)")]
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute(JOBS_TABLE.replace("agent_jobs", "agent_jobs_new", 1))
            new_columns = {r["name"] for r in db.execute("PRAGMA table_info(agent_jobs_new)")}
            columns = ", ".join(c for c in old_columns if c in new_columns)
            db.execute(f"INSERT INTO agent_jobs_new ({columns}) SELECT {columns} FROM agent_jobs")
            db.execute("DROP TABLE agent_jobs")
            db.execute("ALTER TABLE agent_jobs_new RENAME TO agent_jobs")
            problems = db.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                db.execute("ROLLBACK")
                raise RuntimeError(f"Job table upgrade stopped: foreign key problems {problems[:3]}")
            db.execute("COMMIT")
        finally:
            db.execute("PRAGMA foreign_keys=ON")
            db.close()

    def _migrate_targets_table(self) -> None:
        """Rebuild promotion_targets from before event types or outreach (no 'page' or 'outreach' kind)."""
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            row = db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'promotion_targets'"
            ).fetchone()
            if not row or "'outreach'" in row["sql"]:
                return
            old_columns = [r["name"] for r in db.execute("PRAGMA table_info(promotion_targets)")]
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute(TARGETS_TABLE.replace("promotion_targets", "promotion_targets_new", 1))
            new_columns = {r["name"] for r in db.execute("PRAGMA table_info(promotion_targets_new)")}
            columns = ", ".join(c for c in old_columns if c in new_columns)
            db.execute(f"INSERT INTO promotion_targets_new ({columns}) SELECT {columns} FROM promotion_targets")
            db.execute("DROP TABLE promotion_targets")
            db.execute("ALTER TABLE promotion_targets_new RENAME TO promotion_targets")
            db.execute("COMMIT")
        finally:
            db.execute("PRAGMA foreign_keys=ON")
            db.close()

    # ── Jobs ────────────────────────────────────────────────────────────────

    def enqueue(
        self,
        type: str,
        title: str,
        payload: dict[str, Any],
        tools_allowed: list[str],
        *,
        priority: int = 0,
        run_at: datetime | None = None,
        idempotency_key: str | None = None,
        created_by: str = "cli",
        template_key: str | None = None,
        parent_id: int | None = None,
        template_values: dict[str, Any] | None = None,
    ) -> tuple[int, bool]:
        """Add a job. Returns (job_id, created). A repeated idempotency key returns the existing job."""
        stamp = iso(now())
        with self._connect() as db:
            if idempotency_key:
                row = db.execute("SELECT id FROM agent_jobs WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
                if row:
                    return row["id"], False
            cur = db.execute(
                """INSERT INTO agent_jobs (type, title, payload, tools_allowed, priority, run_at,
                       idempotency_key, created_by, created_at, updated_at, template_key, parent_id,
                       template_values)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    type,
                    title,
                    json.dumps(payload),
                    json.dumps(tools_allowed),
                    priority,
                    iso(run_at or now()),
                    idempotency_key,
                    created_by,
                    stamp,
                    stamp,
                    template_key,
                    parent_id,
                    json.dumps(template_values) if template_values is not None else None,
                ),
            )
            return int(cur.lastrowid), True

    def claim_next(self) -> Job | None:
        """Atomically move the next ready job to 'running' and return it."""
        stamp = iso(now())
        with self._connect() as db:
            row = db.execute(
                """UPDATE agent_jobs
                      SET status = 'running', attempts = attempts + 1, started_at = ?, updated_at = ?
                    WHERE id = (SELECT id FROM agent_jobs
                                 WHERE status = 'queued' AND run_at <= ?
                                 ORDER BY priority DESC, run_at, id LIMIT 1)
                RETURNING *""",
                (stamp, stamp, stamp),
            ).fetchone()
        return Job.from_row(row) if row else None

    def requeue_interrupted(self) -> list[int]:
        """Jobs left 'running' by a crash or restart go back in the queue; they resume from their checkpoint.

        A job that was asked to cancel before the crash is cancelled instead.
        """
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                """UPDATE agent_jobs SET status = 'cancelled', finished_at = ?, updated_at = ?,
                       error = COALESCE(error, 'Cancelled from the Task Agent page.')
                    WHERE status = 'running' AND cancel_requested = 1""",
                (stamp, stamp),
            )
            rows = db.execute(
                "UPDATE agent_jobs SET status = 'queued', updated_at = ? WHERE status = 'running' RETURNING id",
                (stamp,),
            ).fetchall()
        return [r["id"] for r in rows]

    def save_checkpoint(self, job_id: int, messages_json: bytes) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
                (messages_json.decode(), iso(now()), job_id),
            )

    def finish(self, job_id: int, result: dict[str, Any]) -> None:
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                """UPDATE agent_jobs SET status = 'done', result = ?, error = NULL,
                       finished_at = ?, updated_at = ? WHERE id = ?""",
                (json.dumps(result), stamp, stamp, job_id),
            )

    def fail(self, job_id: int, error: str) -> None:
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET status = 'failed', error = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (error, stamp, stamp, job_id),
            )

    def retry_later(self, job_id: int, error: str, delay: timedelta) -> None:
        stamp = now()
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET status = 'queued', error = ?, run_at = ?, updated_at = ? WHERE id = ?",
                (error, iso(stamp + delay), iso(stamp), job_id),
            )

    def cancel(self, job_id: int) -> Job:
        """Cancel a job. A queued one stops now; a running one stops at its next step."""
        job = self.require(job_id)
        stamp = iso(now())
        with self._connect() as db:
            if job.status == "queued":
                db.execute(
                    """UPDATE agent_jobs SET status = 'cancelled', error = 'Cancelled from the Task Agent page.',
                           finished_at = ?, updated_at = ? WHERE id = ?""",
                    (stamp, stamp, job_id),
                )
            elif job.status == "running":
                db.execute("UPDATE agent_jobs SET cancel_requested = 1, updated_at = ? WHERE id = ?", (stamp, job_id))
            else:
                raise JobError(f"Job {job_id} has already finished ({job.status}).")
        return self.require(job_id)

    def cancel_requested(self, job_id: int) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT cancel_requested FROM agent_jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(row and row["cancel_requested"])

    def mark_cancelled(self, job_id: int, message: str = "Cancelled from the Task Agent page.") -> None:
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET status = 'cancelled', error = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (message, stamp, stamp, job_id),
            )

    def retry(self, job_id: int) -> Job:
        """Put a failed or cancelled job back in the queue to start over (its old steps stay in the log)."""
        job = self.require(job_id)
        if job.status not in ("failed", "cancelled"):
            raise JobError(f"Only failed or cancelled jobs can be retried (job {job_id} is {job.status}).")
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                """UPDATE agent_jobs SET status = 'queued', attempts = 0, checkpoint = NULL, result = NULL,
                       error = NULL, cancel_requested = 0, run_at = ?, started_at = NULL, finished_at = NULL,
                       updated_at = ? WHERE id = ?""",
                (stamp, stamp, job_id),
            )
        return self.require(job_id)

    def save_for_next_run(
        self, job_id: int, *, title: str, priority: int, template_key: str, template_values: dict[str, Any]
    ) -> Job:
        """New details for a finished job: what "Run again" and the daily run use. What it did stays as it was."""
        with self._connect() as db:
            db.execute(
                """UPDATE agent_jobs SET title = ?, priority = ?, template_key = ?, template_values = ?, updated_at = ?
                   WHERE id = ? AND status = 'done'""",
                (title[:120], priority, template_key, json.dumps(template_values), iso(now()), job_id),
            )
        return self.require(job_id)

    def pin(self, job_id: int, pinned: bool) -> Job:
        self.require(job_id)
        with self._connect() as db:
            db.execute("UPDATE agent_jobs SET pinned = ? WHERE id = ?", (int(pinned), job_id))
        return self.require(job_id)

    def set_daily(self, job_id: int, at: str | None, last: str | None) -> Job:
        self.require(job_id)
        with self._connect() as db:
            db.execute("UPDATE agent_jobs SET daily_at = ?, daily_last = ? WHERE id = ?", (at, last, job_id))
        return self.require(job_id)

    def daily_due(self, day: str, clock: str) -> list[Job]:
        """Daily jobs whose time has come today. One whose last copy is still going waits for it."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT * FROM agent_jobs AS j
                    WHERE daily_at <= ? AND COALESCE(daily_last, '') < ?
                      AND status NOT IN ('queued', 'running', 'waiting_approval')
                      AND NOT EXISTS (SELECT 1 FROM agent_jobs AS c
                                       WHERE c.idempotency_key LIKE 'daily:' || j.id || ':%'
                                         AND c.status IN ('queued', 'running', 'waiting_approval'))
                    ORDER BY id""",
                (clock, day),
            ).fetchall()
        return [Job.from_row(r) for r in rows]

    EDITABLE_STATUSES = ("queued", "failed", "cancelled")

    def editable(self, job_id: int) -> Job:
        """The job, if its details may still be changed (it isn't running and hasn't finished)."""
        job = self.require(job_id)
        if job.status not in self.EDITABLE_STATUSES:
            what = "is running" if job.status == "running" else f"has finished ({job.status})"
            raise JobError(f"Task {job_id} {what}, so it can't be edited. Clone it to make a changed copy.")
        return job

    def replace(
        self,
        job_id: int,
        *,
        title: str,
        payload: dict[str, Any],
        tools_allowed: list[str],
        priority: int,
        template_key: str | None,
        template_values: dict[str, Any] | None,
    ) -> Job:
        """Give a job new details and put it at the start of the queue, keeping its number.

        Only a job that isn't being worked on can change: queued, failed or cancelled. A failed or cancelled one
        starts over with the new details (its old steps stay in the log, like a retry). A running or finished
        job can't be edited: clone it instead.
        """
        self.editable(job_id)
        stamp = iso(now())
        with self._connect() as db:
            # The status check is repeated here so a worker that claimed the job in the meantime wins.
            changed = db.execute(
                f"""UPDATE agent_jobs SET title = ?, payload = ?, tools_allowed = ?, priority = ?, template_key = ?,
                       template_values = ?, status = 'queued', attempts = 0, checkpoint = NULL, result = NULL,
                       error = NULL, cancel_requested = 0, run_at = ?, started_at = NULL, finished_at = NULL,
                       updated_at = ?
                   WHERE id = ? AND status IN ({", ".join("?" * len(self.EDITABLE_STATUSES))})""",
                (
                    title[:120],
                    json.dumps(payload),
                    json.dumps(tools_allowed),
                    priority,
                    template_key,
                    json.dumps(template_values) if template_values is not None else None,
                    stamp,
                    stamp,
                    job_id,
                    *self.EDITABLE_STATUSES,
                ),
            ).rowcount
        if not changed:
            raise JobError(f"Task {job_id} started while you were editing it, so your changes weren't saved.")
        return self.require(job_id)

    def update_payload(self, job_id: int, changes: dict[str, Any]) -> None:
        """Change some fields of a job's payload (e.g. give a promotion's waiting posts the event picture)."""
        with self._connect() as db:
            row = db.execute("SELECT payload FROM agent_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobError(f"There's no task {job_id}.")
            payload = json.loads(row["payload"] or "{}") | changes
            db.execute(
                "UPDATE agent_jobs SET payload = ?, updated_at = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), iso(now()), job_id),
            )

    def rename(self, job_id: int, title: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET title = ?, updated_at = ? WHERE id = ?", (title[:120], iso(now()), job_id)
            )

    def wait_for_joe(self, job_id: int, until: datetime, reason: str) -> None:
        """Park a job until Joe has done something on a site (or the wait runs out). It starts over then."""
        with self._connect() as db:
            db.execute(
                """UPDATE agent_jobs SET status = 'queued', attempts = 0, checkpoint = NULL, error = ?,
                       run_at = ?, updated_at = ? WHERE id = ?""",
                (f"Waiting for you: {reason}"[:500], iso(until), iso(now()), job_id),
            )

    def wake(self, job_id: int) -> None:
        """Run a queued job now instead of at its scheduled time."""
        stamp = iso(now())
        with self._connect() as db:
            db.execute(
                "UPDATE agent_jobs SET run_at = ?, updated_at = ? WHERE id = ? AND status = 'queued'",
                (stamp, stamp, job_id),
            )

    def children(self, parent_id: int) -> list[Job]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM agent_jobs WHERE parent_id = ? ORDER BY id", (parent_id,)).fetchall()
        return [Job.from_row(r) for r in rows]

    def get(self, job_id: int) -> Job | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM agent_jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.from_row(row) if row else None

    def require(self, job_id: int) -> Job:
        job = self.get(job_id)
        if job is None:
            raise LookupError(f"No job {job_id}.")
        return job

    def list(self, status: str | None = None, limit: int = 50) -> list[Job]:
        jobs, _ = self.search([status] if status else None, limit=limit)
        return jobs

    def search(
        self,
        statuses: list[str] | None = None,
        q: str = "",
        *,
        limit: int = 20,
        offset: int = 0,
        include_children: bool = True,
        kept: bool = False,
    ) -> tuple[list[Job], int]:
        """Jobs newest first, filtered by status and title text. `kept`: only pinned and daily ones.
        Returns (page, total matching)."""
        where, params = [], []
        if kept:
            where.append("(pinned = 1 OR daily_at IS NOT NULL)")
        if not include_children:
            where.append("parent_id IS NULL")
        if statuses:
            where.append(f"status IN ({', '.join('?' for _ in statuses)})")
            params.extend(statuses)
        if q.strip():
            where.append("title LIKE ? ESCAPE '\\'")
            params.append("%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as db:
            total = db.execute(f"SELECT COUNT(*) AS n FROM agent_jobs {clause}", params).fetchone()["n"]
            rows = db.execute(
                f"SELECT * FROM agent_jobs {clause} ORDER BY id DESC LIMIT ? OFFSET ?", [*params, limit, offset]
            ).fetchall()
        return [Job.from_row(r) for r in rows], int(total)

    def counts(self) -> dict[str, int]:
        result = dict.fromkeys(JOB_STATUSES, 0)
        with self._connect() as db:
            for row in db.execute("SELECT status, COUNT(*) AS n FROM agent_jobs GROUP BY status"):
                result[row["status"]] = int(row["n"])
        return result

    def step_counts(self, job_ids: list[int]) -> dict[int, int]:
        if not job_ids:
            return {}
        with self._connect() as db:
            rows = db.execute(
                f"SELECT job_id, COUNT(*) AS n FROM agent_steps WHERE job_id IN ({', '.join('?' for _ in job_ids)})"
                " GROUP BY job_id",
                job_ids,
            ).fetchall()
        return {int(r["job_id"]): int(r["n"]) for r in rows}

    # ── Steps (audit trail) ────────────────────────────────────────────────

    def next_step_number(self, job_id: int) -> int:
        with self._connect() as db:
            row = db.execute("SELECT COALESCE(MAX(n), 0) AS n FROM agent_steps WHERE job_id = ?", (job_id,)).fetchone()
        return int(row["n"]) + 1

    def add_step(
        self,
        job_id: int,
        n: int,
        tool: str,
        args: Any,
        result_summary: str,
        *,
        tokens: int | None = None,
        duration_ms: int | None = None,
        screenshot_path: str | None = None,
    ) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO agent_steps (job_id, n, tool, args, result_summary, screenshot_path,
                       tokens, duration_ms, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    n,
                    tool,
                    json.dumps(args, default=str),
                    result_summary,
                    screenshot_path,
                    tokens,
                    duration_ms,
                    iso(now()),
                ),
            )

    def steps(self, job_id: int) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM agent_steps WHERE job_id = ? ORDER BY n", (job_id,)).fetchall()
        return [dict(r) for r in rows]

    # ── Settings saved from the admin page (override .env) ──────────────────

    def setting_overrides(self) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute("SELECT key, value FROM agent_settings").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def save_setting_overrides(self, values: dict[str, Any]) -> None:
        stamp = iso(now())
        with self._connect() as db:
            for key, value in values.items():
                db.execute(
                    """INSERT INTO agent_settings (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (key, json.dumps(value), stamp),
                )

    # ── Worker heartbeat ───────────────────────────────────────────────────

    def heartbeat(self, current_job_id: int | None, current_job_title: str | None) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO worker_state (id, last_seen_at, current_job_id, current_job_title) VALUES (1, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET last_seen_at = excluded.last_seen_at,
                       current_job_id = excluded.current_job_id, current_job_title = excluded.current_job_title""",
                (iso(now()), current_job_id, current_job_title),
            )

    def worker_state(self) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM worker_state WHERE id = 1").fetchone()
        return dict(row) if row else None
