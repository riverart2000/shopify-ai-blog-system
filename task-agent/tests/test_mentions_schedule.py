"""The daily mentions run is queued once a day after run_hour, only when the info@ mailbox can be used; the
mailbox command saves the password without ever showing it."""

from __future__ import annotations

import io
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from mention_config import write_config

from task_agent import cli, mentions
from task_agent.mentions import load_config
from task_agent.worker import Worker

LONDON = ZoneInfo("Europe/London")


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path))
    monkeypatch.setattr(mentions, "load_config", lambda path=None: cfg)
    return cfg


@pytest.fixture
def worker(store, settings):
    return Worker(store, settings, browser=object())  # type: ignore[arg-type]


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 18, hour, minute, tzinfo=LONDON)


def test_queues_once_per_day_after_run_hour(worker, config, store):
    mentions.Mailbox(config).save_password("secret")
    assert worker.queue_due_mentions(at(7, 59)) is None
    job_id = worker.queue_due_mentions(at(8, 0))
    assert job_id is not None
    job = store.get(job_id)
    assert job.type == "find_mentions" and job.payload == {"day": "2026-12-18"}
    assert job.title == "Find mentions 2026-12-18"
    assert worker.queue_due_mentions(at(15, 0)) is None  # a restart or the next check never queues it again
    assert worker.queue_due_mentions(datetime(2026, 12, 19, 8, 5, tzinfo=LONDON)) is not None  # next day


def test_no_password_no_run(worker, config, store):
    assert worker.queue_due_mentions(at(9)) is None
    assert store.search(["queued"], limit=5)[0] == []


def test_cli_reads_password_from_stdin_and_never_prints_it(config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("s3cret-pass\n"))
    monkeypatch.setattr(mentions.Mailbox, "test", lambda self: '(\\HasNoChildren) "." INBOX\n(\\Sent) "." Sent')
    cli.main(["mentions-mailbox", "--stdin"])
    out = capsys.readouterr()
    assert "IMAP ok, SMTP ok" in out.out and "Sent" in out.out
    assert "s3cret-pass" not in out.out + out.err
    assert mentions.Mailbox(config).has_password()


def test_cli_reports_a_failed_login_without_the_password(config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("wrong-pass\n"))

    def refuse(self):
        raise mentions.imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    monkeypatch.setattr(mentions.Mailbox, "test", refuse)
    with pytest.raises(SystemExit) as stop:
        cli.main(["mentions-mailbox", "--stdin"])
    out = capsys.readouterr()
    assert "AUTHENTICATIONFAILED" in str(stop.value)
    assert "wrong-pass" not in out.out + out.err + str(stop.value)
