"""Founder video scripts: thoughts → ideas → clip-shaped scripts → linked to the video they became."""
from __future__ import annotations

import pytest

from db.social_engine import founder_scripts as scripts_db
from db.social_engine.connection import connect


@pytest.mark.asyncio
async def test_schema_has_founder_scripts(se_db):
    async with connect() as conn:
        async with conn.execute("SELECT value FROM social_engine_meta WHERE key='schema_version'") as cur:
            version = int((await cur.fetchone())[0])
        async with conn.execute("PRAGMA table_info(social_founder_scripts)") as cur:
            script_cols = {r[1] for r in await cur.fetchall()}
        async with conn.execute("PRAGMA table_info(social_founder_videos)") as cur:
            video_cols = {r[1] for r in await cur.fetchall()}
    assert version >= 8
    assert {"thoughts", "style", "model_choice", "script_json", "warnings_json", "video_id"} <= script_cols
    assert "script_id" in video_cols


@pytest.mark.asyncio
async def test_script_rows_round_trip(se_db):
    first = await scripts_db.create_script("store_1", {"title": "Old", "created_at": 1})
    sid = await scripts_db.create_script("store_1", {
        "title": "Mat mornings", "product_ids": ["p1"], "script": {"intro": "hi", "segments": []},
    })
    row = await scripts_db.get_script("store_1", sid)
    assert sid.startswith("fs_") and row["status"] == "idea" and row["style"] == "mix"
    assert row["product_ids"] == ["p1"] and row["script"] == {"intro": "hi", "segments": []} and row["warnings"] == []

    assert await scripts_db.update_script("store_1", sid, status="scripted", warnings=["x"])
    row = await scripts_db.get_script("store_1", sid)
    assert row["status"] == "scripted" and row["warnings"] == ["x"]
    assert [r["id"] for r in await scripts_db.list_scripts("store_1")] == [sid, first]

    assert await scripts_db.delete_script("store_1", sid)
    assert await scripts_db.get_script("store_1", sid) is None


# ------------------------------------------------------------ ideas and scripts

import asyncio  # noqa: E402
import json  # noqa: E402

import httpx  # noqa: E402
import pytest_asyncio  # noqa: E402

from db import models as models_db  # noqa: E402
from services.social_engine.ai import llm as llm_mod  # noqa: E402
from services.social_engine.ai.base import LLMResponse  # noqa: E402
from services.social_engine.context import load_store_context  # noqa: E402
from services.social_engine.founder import scripts as founder_scripts  # noqa: E402
from services.social_engine.settings import save_settings  # noqa: E402
from test_social_engine_ai import FakeLLM, _fast_retries  # noqa: E402,F401  (autouse: no retry sleeps)
from test_social_engine_founder import MAT, founder_store  # noqa: E402,F401
from services.social_engine.founder import ingest  # noqa: E402

THOUGHTS = "my mornings on the mat before the school run"


def _script(segments: int = 2, body: list[str] | None = None) -> dict:
    return {
        "intro": "Hi, I'm Joe.", "outro": "See you next time.",
        "youtube_title": "My morning mat routine", "youtube_description": "How I start the day.",
        "segments": [{"hook": f"Hook {i}", "body": body or ["PICK UP the mat", "lie back slowly"], "close": f"Close {i}"}
                     for i in range(segments)],
    }


@pytest_asyncio.fixture
async def sctx(founder_store):
    return await load_store_context(founder_store, correlation_id="scripts_test")


async def _idea(sctx, **extra) -> str:
    return await scripts_db.create_script(sctx.store_id, {"title": "Morning mat", "angle": "How I start the day",
                                                          "thoughts": THOUGHTS, "product_ids": ["p_mat"], **extra})


async def _registry_model(store_id: str) -> str:
    return await models_db.upsert_model({"store_id": store_id, "name": "grok-latest", "provider": "openai",
                                         "model_type": "text", "model_name": "grok-latest", "api_key": "test-key",
                                         "endpoint": "https://api.x.test/v1", "extra_json": "{}", "priority": 0,
                                         "is_active": 1})


@pytest.mark.asyncio
async def test_ideas_from_thoughts(sctx):
    ideas = {"ideas": [
        {"title": "Mat mornings", "angle": "Before the school run", "format": "routine", "product_ids": ["p_mat", "nope"]},
        {"title": "Three mat mistakes", "angle": "What I got wrong", "format": "mistakes", "product_ids": []},
        {"title": "Extra", "angle": "x", "format": "story", "product_ids": []},
    ]}
    fake = FakeLLM(ideas).install()
    ids = await founder_scripts.generate_ideas(sctx, thoughts=THOUGHTS, product_ids=[], count=2, model_choice="local")
    rows = [await scripts_db.get_script(sctx.store_id, i) for i in ids]
    assert len(rows) == 2 and {r["status"] for r in rows} == {"idea"}
    assert rows[0]["model_choice"] == "local" and rows[0]["thoughts"] == THOUGHTS
    assert rows[0]["product_ids"] == ["p_mat"]
    prompt = fake.prompt()
    assert THOUGHTS in prompt and MAT["title"] in prompt and "£" not in prompt


@pytest.mark.asyncio
async def test_script_in_mix_style(sctx):
    fake = FakeLLM(_script()).install()
    script_id = await _idea(sctx)
    row = await founder_scripts.write_script(sctx, script_id)
    assert row["status"] == "scripted" and row["script"]["segments"][0]["hook"] == "Hook 0"
    assert row["warnings"] == [] and row["error"] == ""
    assert founder_scripts.STYLES["mix"] in fake.prompt()


@pytest.mark.asyncio
async def test_wrong_segment_count_is_repaired(sctx):
    fake = FakeLLM(_script(1), _script(2)).install()
    row = await founder_scripts.write_script(sctx, await _idea(sctx))
    assert row["status"] == "scripted" and len(row["script"]["segments"]) == 2
    assert len(fake.requests) == 2


@pytest.mark.asyncio
async def test_health_claims_become_warnings(sctx):
    FakeLLM(_script(body=["this cures back pain", "SHOW the mat"])).install()
    row = await founder_scripts.write_script(sctx, await _idea(sctx))
    assert row["status"] == "scripted" and row["warnings"]


@pytest.mark.asyncio
async def test_failure_marks_failed_and_never_switches_model(sctx, monkeypatch):
    model_id = await _registry_model(sctx.store_id)
    await save_settings(sctx.store_id, {"ai": {"fallback_model_id": model_id}})
    sctx = await load_store_context(sctx.store_id, correlation_id="scripts_test")
    called = []

    async def _never(self, request, ctx, *, operation="llm.complete"):
        called.append(operation)
        raise AssertionError("fallback must not be used")

    monkeypatch.setattr(llm_mod.RegistryModelProvider, "complete", _never)
    FakeLLM(httpx.Response(500, text="boom")).install()
    script_id = await _idea(sctx)
    with pytest.raises(Exception):
        await founder_scripts.write_script(sctx, script_id)
    row = await scripts_db.get_script(sctx.store_id, script_id)
    assert row["status"] == "failed" and row["error"]
    assert called == []


@pytest.mark.asyncio
async def test_chosen_registry_model_is_used_alone(sctx, monkeypatch):
    model_id = await _registry_model(sctx.store_id)

    async def _grok(self, request, ctx, *, operation="llm.complete"):
        return LLMResponse(text=json.dumps(_script()), model="grok-latest", provider="registry")

    monkeypatch.setattr(llm_mod.RegistryModelProvider, "complete", _grok)
    fake = FakeLLM(_script()).install()
    row = await founder_scripts.write_script(sctx, await _idea(sctx, model_choice=model_id))
    assert row["status"] == "scripted" and len(fake.requests) == 0

    missing = await _idea(sctx, model_choice="no-such-model")
    with pytest.raises(Exception):
        await founder_scripts.write_script(sctx, missing)
    row = await scripts_db.get_script(sctx.store_id, missing)
    assert row["status"] == "failed" and "no-such-model" in row["error"]


@pytest.mark.asyncio
async def test_cancelled_generation_is_not_left_writing(sctx, monkeypatch):
    async def _cancelled(self, request, ctx, *, operation="llm.complete"):
        raise asyncio.CancelledError()

    monkeypatch.setattr(llm_mod.OpenAICompatibleProvider, "complete", _cancelled)
    script_id = await _idea(sctx)
    with pytest.raises(asyncio.CancelledError):
        await founder_scripts.write_script(sctx, script_id)
    row = await scripts_db.get_script(sctx.store_id, script_id)
    assert row["status"] == "failed" and "stopped" in row["error"].lower()


@pytest.mark.asyncio
async def test_import_stopgap_scripts(sctx):
    items = [{"title": f"Video {i}", "angle": "a", "format": "story", "product_ids": ["p_mat"], "style": "mix",
              "script": _script()} for i in range(2)]
    ids = await founder_scripts.import_scripts(sctx, items)
    rows = [await scripts_db.get_script(sctx.store_id, i) for i in ids]
    assert [r["status"] for r in rows] == ["scripted", "scripted"]
    assert rows[1]["title"] == "Video 1" and len(rows[1]["script"]["segments"]) == 2


# ------------------------------------------------------------------- API + linking

from db.social_engine import founder as videos_db  # noqa: E402
from db.social_engine import jobs as jobs_db  # noqa: E402
from routes.social_engine import founder as founder_routes  # noqa: E402
from routes.social_engine import founder_scripts as script_routes  # noqa: E402
from services.social_engine.errors import ValidationError  # noqa: E402
from services.social_engine.jobs.queue import enqueue  # noqa: E402
from test_social_engine_founder import fake_postiz  # noqa: E402,F401


async def _scripted(sctx, **extra) -> str:
    return (await founder_scripts.import_scripts(sctx, [{
        "title": "Morning mat", "angle": "How I start the day", "format": "routine", "product_ids": ["p_mat"],
        "style": "mix", "script": _script(), **extra}]))[0]


@pytest.mark.asyncio
async def test_write_twice_is_refused(sctx):
    script_id = await _idea(sctx)
    request = script_routes.WriteRequest(style="bullets", model="local", notes="talk about the cold floor")
    await script_routes.write_founder_script(script_id, request)
    row = await scripts_db.get_script(sctx.store_id, script_id)
    assert row["status"] == "writing" and row["style"] == "bullets"
    assert row["thoughts"] == THOUGHTS + "\n\ntalk about the cold floor"
    assert len(await jobs_db.list_jobs(store_id=sctx.store_id, job_type="founder.script", status="queued")) == 1
    with pytest.raises(ValidationError):
        await script_routes.write_founder_script(script_id, request)


@pytest.mark.asyncio
async def test_link_from_youtube_link(sctx, fake_postiz):
    script_id = await _scripted(sctx)
    out = await founder_routes.add_youtube_url(founder_routes.UrlRequest(
        url="https://youtu.be/dQw4w9WgXcQ", script_id=script_id))
    video = await videos_db.get_video(sctx.store_id, out["video"]["id"])
    assert video["title"] == "My morning mat routine" and video["product_ids"] == ["p_mat"]
    assert video["script_id"] == script_id and "Hook 0" in video["note"]
    script = await scripts_db.get_script(sctx.store_id, script_id)
    assert script["status"] == "recorded" and script["video_id"] == video["id"]
    assert out["video"]["script_title"] == "Morning mat"


@pytest.mark.asyncio
async def test_link_existing_video_and_delete_script(sctx, fake_postiz):
    video = await ingest.ingest_url(sctx, "https://youtu.be/dQw4w9WgXcQ", note="acupressure mat every evening")
    script_id = await _scripted(sctx)
    await founder_routes.link_video_script(video["id"], founder_routes.LinkRequest(script_id=script_id))
    assert (await scripts_db.get_script(sctx.store_id, script_id))["status"] == "recorded"
    await script_routes.delete_founder_script(script_id)
    listed = (await founder_routes.list_founder_videos())["videos"]
    assert [v["id"] for v in listed] == [video["id"]] and listed[0]["script_title"] == ""


@pytest.mark.asyncio
async def test_list_reports_ideas_pending_and_error(sctx):
    out = await script_routes.list_founder_scripts()
    assert out["ideas"] == {"pending": False, "error": ""} and out["last_model"] == "local"
    assert out["model_choices"][0]["id"] == "local"
    job_id, _ = await enqueue("founder.ideas", {"thoughts": "x"}, store_id=sctx.store_id)
    assert (await script_routes.list_founder_scripts())["ideas"]["pending"] is True
    async with connect() as conn:
        await conn.execute("UPDATE social_jobs SET status='failed', last_error='model offline' WHERE id=?", (job_id,))
        await conn.commit()
    assert (await script_routes.list_founder_scripts())["ideas"] == {"pending": False, "error": "model offline"}


@pytest.mark.asyncio
async def test_edit_rechecks_claims(sctx):
    script_id = await _scripted(sctx)
    script = _script()
    script["segments"][0]["hook"] = "This mat cures back pain"
    await script_routes.edit_founder_script(script_id, script_routes.EditRequest(
        title="Mat mornings", script=founder_scripts.ScriptOut.model_validate(script)))
    row = await scripts_db.get_script(sctx.store_id, script_id)
    assert row["title"] == "Mat mornings" and row["warnings"] and row["status"] == "scripted"


@pytest.mark.asyncio
async def test_relinking_frees_the_old_script(sctx, fake_postiz):
    video = await ingest.ingest_url(sctx, "https://youtu.be/dQw4w9WgXcQ")
    first, second = await _scripted(sctx), await _scripted(sctx, title="Second")
    await founder_scripts.link_script(sctx, video["id"], first)
    await founder_scripts.link_script(sctx, video["id"], second)
    old = await scripts_db.get_script(sctx.store_id, first)
    assert old["status"] == "scripted" and old["video_id"] == ""
    assert (await scripts_db.get_script(sctx.store_id, second))["status"] == "recorded"


# ------------------------------------------------------------------- review fixes

from test_social_engine_founder import MASSAGE_GUN  # noqa: E402


@pytest.mark.asyncio
async def test_script_left_writing_without_a_job_shows_failed(sctx):
    script_id = await _idea(sctx)
    await scripts_db.update_script(sctx.store_id, script_id, status="writing")   # process died, job already given up
    listed = {s["id"]: s for s in (await script_routes.list_founder_scripts())["scripts"]}
    assert listed[script_id]["status"] == "failed" and "stopped" in listed[script_id]["error"].lower()
    await script_routes.write_founder_script(script_id, script_routes.WriteRequest())
    assert (await scripts_db.get_script(sctx.store_id, script_id))["status"] == "writing"


@pytest.mark.asyncio
async def test_edit_refused_while_writing(sctx):
    script_id = await _scripted(sctx)
    await script_routes.write_founder_script(script_id, script_routes.WriteRequest(notes="more"))
    with pytest.raises(ValidationError):
        await script_routes.edit_founder_script(script_id, script_routes.EditRequest(
            title="x", script=founder_scripts.ScriptOut.model_validate(_script())))


@pytest.mark.asyncio
async def test_deleting_either_side_frees_the_other(sctx, fake_postiz):
    video = await ingest.ingest_url(sctx, "https://youtu.be/dQw4w9WgXcQ")
    script_id = await _scripted(sctx)
    await founder_scripts.link_script(sctx, video["id"], script_id)
    await script_routes.delete_founder_script(script_id)
    assert (await videos_db.get_video(sctx.store_id, video["id"]))["script_id"] == ""

    second = await _scripted(sctx, title="Second")
    await founder_scripts.link_script(sctx, video["id"], second)
    await videos_db.update_video(sctx.store_id, video["id"], status="done")
    await founder_routes.delete_video(video["id"])
    row = await scripts_db.get_script(sctx.store_id, second)
    assert row["status"] == "scripted" and row["video_id"] == ""


@pytest.mark.asyncio
async def test_script_products_win_over_matched_ones(sctx, fake_postiz):
    video = await ingest.ingest_url(sctx, "https://youtu.be/dQw4w9WgXcQ", note="why I use the acupressure mat every evening")
    assert video["product_ids"] == ["p_mat"]
    script_id = await _scripted(sctx, product_ids=[MASSAGE_GUN["product_id"]])
    linked = await founder_scripts.link_script(sctx, video["id"], script_id)
    assert linked["product_ids"] == ["p_gun"]


@pytest.mark.asyncio
async def test_lengths_come_from_settings(sctx):
    await save_settings(sctx.store_id, {"founder_videos": {"youtube_title_chars": 55, "summary_chars": 100}})
    sctx = await load_store_context(sctx.store_id, correlation_id="scripts_test")
    fake = FakeLLM(_script()).install()
    row = await founder_scripts.write_script(sctx, await _idea(sctx))
    assert "under 55 characters" in fake.prompt()
    long_row = {**row, "angle": "x" * 300}
    assert len(founder_scripts.script_summary(sctx, long_row)) == 100


def test_every_social_router_is_prefixed_and_needs_the_api_key():
    from routes.social_engine import ROUTERS
    from routes.social_engine.common import require_api_key
    for router in ROUTERS:
        assert router.prefix.startswith("/api/social-engine")
        if router.prefix != "/api/social-engine/webhooks":   # Postiz webhooks carry their own token in the URL
            assert any(dep.dependency is require_api_key for dep in router.dependencies), router.prefix


@pytest.mark.asyncio
async def test_studio_time_limit_applies_to_the_chosen_model(sctx):
    await save_settings(sctx.store_id, {"founder_videos": {"model_timeout_seconds": 300}})
    sctx = await load_store_context(sctx.store_id, correlation_id="scripts_test")
    local = founder_scripts.router_for(sctx, "local").primary
    assert local.timeout == 300
    model_id = await _registry_model(sctx.store_id)          # stored with no timeout: the provider default would apply
    record = await founder_scripts.router_for(sctx, model_id).primary._record()
    assert record.extra["timeout"] == 300 and json.loads((await models_db.get_model(model_id))["extra_json"]) == {}


@pytest.mark.asyncio
async def test_registry_timeout_message_is_readable(sctx, monkeypatch):
    model_id = await _registry_model(sctx.store_id)

    async def _slow(self, prompt, system_prompt=""):
        raise httpx.ReadTimeout("")

    from providers.openai_provider import OpenAITextProvider
    monkeypatch.setattr(OpenAITextProvider, "generate_raw", _slow)
    script_id = await _idea(sctx, model_choice=model_id)
    with pytest.raises(Exception):
        await founder_scripts.write_script(sctx, script_id)
    error = (await scripts_db.get_script(sctx.store_id, script_id))["error"]
    assert "fallback model" not in error and "no reply within" in error


# ------------------------------------------------------------- notes + script length

@pytest.mark.asyncio
async def test_notes_save_carry_on_and_delete(sctx):
    first = (await script_routes.save_founder_note(script_routes.NoteRequest(body="Mornings on the mat")))["note"]
    again = (await script_routes.save_founder_note(script_routes.NoteRequest(id=first["id"], body="Mornings on the mat\nand more")))["note"]
    assert again["id"] == first["id"] and again["body"].endswith("and more")
    second = (await script_routes.save_founder_note(script_routes.NoteRequest(body="Travel bag")))["note"]
    assert [n["id"] for n in (await script_routes.list_founder_notes())["notes"]] == [second["id"], first["id"]]
    with pytest.raises(ValidationError):
        await script_routes.save_founder_note(script_routes.NoteRequest(body="   "))
    await save_settings(sctx.store_id, {"founder_videos": {"note_max_chars": 1000}})
    with pytest.raises(ValidationError):
        await script_routes.save_founder_note(script_routes.NoteRequest(id=first["id"], body="x" * 1001))
    await script_routes.delete_founder_note(first["id"])
    assert [n["id"] for n in (await script_routes.list_founder_notes())["notes"]] == [second["id"]]


@pytest.mark.asyncio
async def test_long_thoughts_go_to_ideas(sctx):
    out = await script_routes.request_ideas(script_routes.IdeasRequest(thoughts="x" * 10000, count=2))
    assert out["ok"]
    await save_settings(sctx.store_id, {"founder_videos": {"note_max_chars": 5000}})
    with pytest.raises(ValidationError):
        await script_routes.request_ideas(script_routes.IdeasRequest(thoughts="x" * 6000, count=2))


@pytest.mark.asyncio
async def test_chosen_length_is_kept_and_used(sctx):
    script_id = await _idea(sctx)
    await script_routes.write_founder_script(script_id, script_routes.WriteRequest(minutes=3))
    assert (await scripts_db.get_script(sctx.store_id, script_id))["minutes"] == 3
    fake = FakeLLM(_script()).install()
    await founder_scripts.write_script(sctx, script_id)
    assert "3-minute video" in fake.prompt()
    with pytest.raises(ValidationError):
        await script_routes.write_founder_script(script_id, script_routes.WriteRequest(minutes=999))
    listed = await script_routes.list_founder_scripts()
    assert {"script_minutes_min", "script_minutes_max", "note_max_chars", "note_autosave_seconds"} <= set(listed["settings"])
