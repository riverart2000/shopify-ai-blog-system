"""Pin, run again, edit a finished task, and run daily."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr

from task_agent.api import AppContext, create_app
from task_agent.worker import Worker

DAY1 = datetime(2026, 7, 1, 7, 59, tzinfo=UTC)  # 08:59 in the UK
DAY1_LATER = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)
DAY2 = datetime(2026, 7, 2, 10, 0, tzinfo=UTC)


@pytest.fixture
async def client(settings, store):
    ctx = AppContext.build(store, settings.model_copy(update={"task_agent_api_key": SecretStr("k")}))
    transport = httpx.ASGITransport(app=create_app(ctx))
    async with httpx.AsyncClient(transport=transport, base_url="http://agent", headers={"x-api-key": "k"}) as c:
        yield c


@pytest.fixture
async def done(client, store) -> int:
    body = {"template_key": "research", "values": {"question": "Is Meetup free?"}}
    job_id = (await client.post("/api/jobs", json=body)).json()["job"]["id"]
    store.claim_next()
    store.finish(job_id, {"answer": "No"})
    return job_id


async def test_run_again_uses_the_edited_details_and_keeps_the_old_result(client, store, done):
    body = {"template_key": "research", "values": {"question": "Is Luma free?"}}
    edited = await client.post(f"/api/jobs/{done}/edit", json=body)
    assert edited.status_code == 200 and edited.json()["job"]["status"] == "done"
    new = (await client.post(f"/api/jobs/{done}/again")).json()["job"]
    assert new["id"] != done and store.require(new["id"]).payload["question"] == "Is Luma free?"
    old = store.require(done)
    assert old.result == {"answer": "No"} and old.payload["question"] == "Is Meetup free?"


async def test_pinned_and_daily_tasks_are_kept_at_the_top(client, done):
    assert (await client.get("/api/jobs?kept=true")).json()["jobs"] == []
    assert (await client.post(f"/api/jobs/{done}/pin", json={"pinned": True})).json()["job"]["pinned"] is True
    assert [j["id"] for j in (await client.get("/api/jobs?kept=true")).json()["jobs"]] == [done]
    await client.post(f"/api/jobs/{done}/pin", json={"pinned": False})
    assert (await client.post(f"/api/jobs/{done}/daily", json={"at": "09:00"})).json()["job"]["daily_at"] == "09:00"
    assert [j["id"] for j in (await client.get("/api/jobs?kept=true")).json()["jobs"]] == [done]
    assert (await client.post(f"/api/jobs/{done}/daily", json={"at": "25:00"})).status_code == 422
    assert (await client.post(f"/api/jobs/{done}/daily", json={"at": ""})).json()["job"]["daily_at"] is None


async def test_daily_starts_one_copy_a_day_and_never_two_at_once(settings, store, done):
    worker = Worker(store, settings, model="test", browser=object())
    store.set_daily(done, "09:00", None)

    async def copies(at: datetime) -> int:
        await worker.check_daily_tasks(at)
        return len([j for j in store.search(limit=50)[0] if j.created_by == "daily"])

    assert await copies(DAY1) == 0  # one minute early, UK time
    assert await copies(DAY1_LATER) == 1
    assert await copies(DAY1_LATER) == 1
    assert await copies(DAY2) == 1  # yesterday's is still going
    store.finish(store.claim_next().id, {"answer": "x"})
    assert await copies(DAY2) == 2


async def test_a_daily_run_that_cannot_start_shows_as_failed(settings, store, done):
    worker = Worker(store, settings, model="test", browser=object())
    store.set_daily(done, "09:00", None)
    with store._connect() as db:
        db.execute("UPDATE agent_jobs SET template_key = 'gone' WHERE id = ?", (done,))
    await worker.check_daily_tasks(DAY2)
    (failed,) = store.search(["failed"])[0]
    assert "has been deleted" in failed.error


async def test_a_task_made_without_the_form_cannot_run_daily(client, store):
    job_id, _ = store.enqueue("research", "x", {"question": "abcdef"}, [])
    answer = await client.post(f"/api/jobs/{job_id}/daily", json={"at": "09:00"})
    assert answer.status_code == 400 and "template form" in answer.json()["detail"]
