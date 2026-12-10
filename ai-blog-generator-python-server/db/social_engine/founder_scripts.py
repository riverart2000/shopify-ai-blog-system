"""Founder video scripts: ideas and clip-shaped scripts written from the owner's thoughts."""
from __future__ import annotations

import json
from typing import Any

from .connection import connect, new_id, now

_JSON = {"product_ids": ("product_ids_json", list), "script": ("script_json", dict), "warnings": ("warnings_json", list)}
_COLUMNS = (
    "id", "store_id", "status", "title", "angle", "format", "thoughts", "style", "model_choice",
    "product_ids_json", "script_json", "warnings_json", "error", "video_id", "minutes", "created_at", "updated_at",
)


def _row(row: Any) -> dict:
    data = dict(row)
    for key, (column, kind) in _JSON.items():
        try:
            value = json.loads(data.pop(column) or "null")
        except ValueError:
            value = None
        data[key] = value if isinstance(value, kind) else kind()
    return data


def _encode(fields: dict) -> dict:
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if key in _JSON:
            column, kind = _JSON[key]
            out[column] = json.dumps(value or kind())
        else:
            out[key] = value
    return out


async def create_script(store_id: str, script: dict) -> str:
    script_id = script.get("id") or new_id("fs")
    data = _encode({**script, "id": script_id, "store_id": store_id})
    data.setdefault("created_at", now())
    data.setdefault("updated_at", data["created_at"])
    columns = [c for c in _COLUMNS if c in data]
    async with connect() as conn:
        await conn.execute(
            f"INSERT INTO social_founder_scripts ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            [data[c] for c in columns],
        )
        await conn.commit()
    return script_id


async def get_script(store_id: str, script_id: str) -> dict | None:
    async with connect() as conn:
        async with conn.execute(
            "SELECT * FROM social_founder_scripts WHERE store_id=? AND id=?", (store_id, script_id),
        ) as cur:
            row = await cur.fetchone()
    return _row(row) if row else None


async def list_scripts(store_id: str, *, limit: int = 200) -> list[dict]:
    async with connect() as conn:
        async with conn.execute(
            "SELECT * FROM social_founder_scripts WHERE store_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (store_id, int(limit)),
        ) as cur:
            rows = await cur.fetchall()
    return [_row(r) for r in rows]


async def update_script(store_id: str, script_id: str, **fields: Any) -> bool:
    data = _encode(fields)
    data["updated_at"] = now()
    columns = [c for c in data if c in _COLUMNS and c not in ("id", "store_id", "created_at")]
    async with connect() as conn:
        cur = await conn.execute(
            f"UPDATE social_founder_scripts SET {', '.join(f'{c}=?' for c in columns)} WHERE store_id=? AND id=?",
            [data[c] for c in columns] + [store_id, script_id],
        )
        await conn.commit()
        return cur.rowcount > 0


async def delete_script(store_id: str, script_id: str) -> bool:
    async with connect() as conn:
        cur = await conn.execute("DELETE FROM social_founder_scripts WHERE store_id=? AND id=?", (store_id, script_id))
        await conn.commit()
        return cur.rowcount > 0


# ------------------------------------------------------------------ notes

async def save_note(store_id: str, note_id: str, body: str) -> dict | None:
    """Create a note (empty id) or update one; returns the saved note, or None if `note_id` is not this store's."""
    timestamp = now()
    async with connect() as conn:
        if note_id:
            cur = await conn.execute(
                "UPDATE social_founder_notes SET body=?, updated_at=? WHERE store_id=? AND id=?",
                (body, timestamp, store_id, note_id),
            )
            if cur.rowcount == 0:
                return None
        else:
            note_id = new_id("fn")
            await conn.execute(
                "INSERT INTO social_founder_notes(id, store_id, body, created_at, updated_at) VALUES (?,?,?,?,?)",
                (note_id, store_id, body, timestamp, timestamp),
            )
        await conn.commit()
    return await get_note(store_id, note_id)


async def get_note(store_id: str, note_id: str) -> dict | None:
    async with connect() as conn:
        async with conn.execute("SELECT * FROM social_founder_notes WHERE store_id=? AND id=?", (store_id, note_id)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def list_notes(store_id: str, *, limit: int = 200) -> list[dict]:
    async with connect() as conn:
        async with conn.execute(
            "SELECT * FROM social_founder_notes WHERE store_id=? ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (store_id, int(limit)),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def delete_note(store_id: str, note_id: str) -> bool:
    async with connect() as conn:
        cur = await conn.execute("DELETE FROM social_founder_notes WHERE store_id=? AND id=?", (store_id, note_id))
        await conn.commit()
        return cur.rowcount > 0
