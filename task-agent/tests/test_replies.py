"""Sites that write back to a promotion's email get an answer; group posts stay apart even when the worker is late."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic_ai import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from task_agent.db import iso, now
from task_agent.event_types import EventTypeStore
from task_agent.promotion import PromotionStore
from task_agent.tasks.replies import queue_answers
from task_agent.worker import run_job

EVENT = {"title": "Lyceum Tavern Comedy Show", "starts_at": "2099-01-03T19:00", "image_url": "https://x.example/p.jpg"}


def emailed_place(store) -> tuple[int, int]:
    promotion, _ = store.enqueue("promote_event", "Show", {}, [])
    targets = PromotionStore(store)
    target = targets.add(promotion, kind="listing", name="London Now", url="https://londonnow.example")
    job, _ = store.enqueue("promote_post", "Show → London Now", {
        "target_id": target, "promotion_id": promotion, "kind": "listing", "name": "London Now",
        "url": "https://londonnow.example", "event": EVENT, "event_urls": [], "event_type": "comedy",
        "emailed_to": "events@londonnow.example", "email_ids": ["<ours@joebains.com>"], "email_body": "Please list us",
    }, [], run_at=now() + timedelta(days=1))  # fmt: skip
    targets.update(target, job_id=job, status="skipped")
    return target, job


def mail(**values) -> dict:
    return {
        "from": "Sam", "from_address": "sam@londonnow.example", "subject": "Re: Please list our show",
        "text": "Can you send a picture?", "message_id": "<theirs@londonnow.example>", "received": now(),
        "in_reply_to": "<ours@joebains.com>", "references": [], "automatic": False, **values,
    }  # fmt: skip


async def test_a_site_that_writes_back_gets_one_reply(store, settings, monkeypatch):
    inbox = [
        mail(),
        mail(message_id="<spam@x>", in_reply_to="", from_address="stranger@x.example"),
        mail(message_id="<robot@x>", automatic=True),
    ]
    sent = []

    async def recent(self, key, **_):
        return inbox

    async def send(self, key, to, subject, body, *, in_reply_to=""):
        sent.append((key, to, subject, in_reply_to))
        return "<ours2@joebains.com>"

    monkeypatch.setattr(EventTypeStore, "recent_messages", recent)
    monkeypatch.setattr(EventTypeStore, "send_email", send)
    target, place_job = emailed_place(store)
    queued = await queue_answers(store)
    assert len(queued) == 1 and await queue_answers(store) == []  # each email is answered once

    turns = iter(["Here it is", "Here it is again"])

    def model(messages, info: AgentInfo) -> ModelResponse:
        if body := next(turns, None):
            return ModelResponse(parts=[ToolCallPart("send_reply", {"body": body})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer": "Sent them the picture."})])

    assert await run_job(store.claim_next(), store, settings, FunctionModel(model)) == "done"
    assert sent == [("comedy", "sam@londonnow.example", "Re: Please list our show", "<theirs@londonnow.example>")]
    assert store.require(place_job).payload["email_ids"] == ["<ours@joebains.com>", "<ours2@joebains.com>"]
    assert "Sent them the picture." in PromotionStore(store).get(target)["note"]


def test_group_posts_that_are_due_together_are_moved_apart(store):
    promotion, _ = store.enqueue("promote_event", "Show", {}, [])
    targets = PromotionStore(store)
    ids = []
    for n in range(3):
        target = targets.add(promotion, kind="group", name=f"G{n}", url=f"https://www.facebook.com/groups/{n}")
        job, _ = store.enqueue("promote_post", f"G{n}", {"event": EVENT}, [], run_at=now())
        targets.update(target, job_id=job, status="queued", scheduled_at=iso(now()))
        ids.append((target, job))
    start = now()
    targets.keep_apart(ZoneInfo("Europe/London"))
    times = [datetime.fromisoformat(targets.get(t)["scheduled_at"]) for t, _ in ids]
    # Stored times have no fractions of a second.
    assert all(b - a >= timedelta(minutes=29, seconds=59) for a, b in zip([start, *times], times, strict=False))
    assert [store.require(j).run_at for _, j in ids] == [targets.get(t)["scheduled_at"] for t, _ in ids]
