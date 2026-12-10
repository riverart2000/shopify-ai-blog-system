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
