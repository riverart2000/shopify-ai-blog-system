"""Free books: storage, planning/writing, cover + PDF, Shopify publish, signup, API."""
from __future__ import annotations

import pytest

from db.social_engine import founder_books as books_db
from db.social_engine.connection import connect


@pytest.mark.asyncio
async def test_schema_has_books(se_db):
    async with connect() as conn:
        async with conn.execute("PRAGMA table_info(social_founder_books)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        async with conn.execute("SELECT value FROM social_engine_meta WHERE key='schema_version'") as cur:
            version = int((await cur.fetchone())[0])
    assert version >= 10
    assert {"handle", "kind", "status", "outline_json", "chapters_json", "note_ids_json", "script_ids_json",
            "cover_art_path", "cover_path", "pdf_path", "published", "sort", "metaobject_id", "pdf_url",
            "warnings_json"} <= cols


@pytest.mark.asyncio
async def test_book_crud_and_unique_handles(se_db):
    first = await books_db.create_book("store_1", {"title": "Morning Mat!", "sort": 1,
                                                   "outline": [{"title": "One", "summary": "s"}]})
    second = await books_db.create_book("store_1", {"title": "Morning mat", "sort": 0})
    a, b = await books_db.get_book("store_1", first), await books_db.get_book("store_1", second)
    assert a["handle"] == "morning-mat" and b["handle"] == "morning-mat-2"
    assert a["outline"] == [{"title": "One", "summary": "s"}] and a["chapters"] == [] and a["status"] == "draft"
    assert (await books_db.get_book_by_handle("store_1", "morning-mat-2"))["id"] == second
    assert [x["id"] for x in await books_db.list_books("store_1")] == [second, first]
    assert await books_db.update_book("store_1", first, chapters=[{"title": "One", "body": "b"}], published=1)
    assert (await books_db.get_book("store_1", first))["chapters"][0]["body"] == "b"
    assert await books_db.delete_book("store_1", first)
    assert await books_db.get_book("store_1", first) is None


# ------------------------------------------------------------------ planning and writing

import httpx  # noqa: E402

from db.social_engine import founder_scripts as scripts_db  # noqa: E402
from services.social_engine.founder import books  # noqa: E402
from test_social_engine_ai import FakeLLM, _fast_retries  # noqa: E402,F401
from test_social_engine_founder import MAT, founder_store  # noqa: E402,F401
from test_social_engine_founder_scripts import _script, sctx  # noqa: E402,F401

NOTE = "Every evening I lie on the acupressure mat for ten minutes before bed."


def _plan(chapters: int = 2) -> dict:
    return {"title": "The Evening Reset", "subtitle": "Ten minutes a night", "blurb": "A short guide.",
            "outline": [{"title": f"Chapter {i + 1}", "summary": f"About part {i + 1}"} for i in range(chapters)]}


async def _book(sctx, **extra) -> str:
    note = await scripts_db.save_note(sctx.store_id, "", NOTE)
    script_id = await scripts_db.create_script(sctx.store_id, {"title": "Mat mornings", "status": "scripted",
                                                               "product_ids": ["p_mat"], "script": _script()})
    return await books_db.create_book(sctx.store_id, {
        "title": "Evening reset", "direction": "A gentle evening routine", "note_ids": [note["id"]],
        "script_ids": [script_id], "chapters_count": 2, **extra})


@pytest.mark.asyncio
async def test_plan_from_notes_and_scripts(sctx):
    fake = FakeLLM(_plan()).install()
    book = await books.plan_book(sctx, await _book(sctx))
    assert book["status"] == "planned" and book["title"] == "The Evening Reset"
    assert [c["title"] for c in book["outline"]] == ["Chapter 1", "Chapter 2"]
    prompt = fake.prompt()
    assert NOTE in prompt and "Hook 0" in prompt and MAT["title"] in prompt and "£" not in prompt


@pytest.mark.asyncio
async def test_wrong_chapter_count_is_repaired(sctx):
    fake = FakeLLM(_plan(3), _plan(2)).install()
    book = await books.plan_book(sctx, await _book(sctx))
    assert len(book["outline"]) == 2 and len(fake.requests) == 2


@pytest.mark.asyncio
async def test_write_saves_each_chapter_and_resumes(sctx):
    book_id = await _book(sctx, status="planned", outline=_plan()["outline"])
    FakeLLM({"body": "First chapter text."}, httpx.Response(500, text="boom")).install()
    with pytest.raises(Exception):
        await books.write_chapters(sctx, book_id)
    book = await books_db.get_book(sctx.store_id, book_id)
    assert book["status"] == "failed" and book["error"]
    assert [c["body"] for c in book["chapters"]] == ["First chapter text.", ""]
    fake = FakeLLM({"body": "Second chapter text."}).install()
    book = await books.write_chapters(sctx, book_id)
    assert book["status"] == "written" and len(fake.requests) == 1
    assert [c["body"] for c in book["chapters"]] == ["First chapter text.", "Second chapter text."]


@pytest.mark.asyncio
async def test_chapter_claims_warn(sctx):
    book_id = await _book(sctx, status="planned", outline=_plan()["outline"])
    FakeLLM({"body": "This mat cures insomnia."}).install()
    book = await books.write_chapters(sctx, book_id)
    assert book["status"] == "written" and book["warnings"]


@pytest.mark.asyncio
async def test_rewrite_one_chapter_keeps_others(sctx):
    book_id = await _book(sctx, status="written", outline=_plan()["outline"],
                          chapters=[{"title": "Chapter 1", "body": "Old one"}, {"title": "Chapter 2", "body": "Old two"}])
    fake = FakeLLM({"body": "New two"}).install()
    book = await books.rewrite_chapter(sctx, book_id, 1, "mention the cold floor")
    assert [c["body"] for c in book["chapters"]] == ["Old one", "New two"] and book["status"] == "written"
    assert "mention the cold floor" in fake.prompt() and "Old two" in fake.prompt()
