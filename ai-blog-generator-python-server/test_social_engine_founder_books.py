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
