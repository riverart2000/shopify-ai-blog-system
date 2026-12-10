"""Free books: PDF books from founder notes and scripts (or uploaded ready-made) for the Free guides page."""
from __future__ import annotations

import json
import re
from typing import Any

from .connection import connect, new_id, now

_JSON = {
    "note_ids": ("note_ids_json", list), "script_ids": ("script_ids_json", list), "outline": ("outline_json", list),
    "chapters": ("chapters_json", list), "warnings": ("warnings_json", list),
}
_COLUMNS = (
    "id", "store_id", "handle", "kind", "status", "title", "subtitle", "blurb", "direction", "note_ids_json",
    "script_ids_json", "model_choice", "chapters_count", "outline_json", "chapters_json", "cover_prompt",
    "cover_model_id", "cover_art_path", "cover_path", "pdf_path", "published", "sort", "metaobject_id", "cover_url",
    "pdf_url", "warnings_json", "error", "created_at", "updated_at",
)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-") or "book"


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


async def _free_handle(conn: Any, store_id: str, base: str) -> str:
    async with conn.execute("SELECT handle FROM social_founder_books WHERE store_id=?", (store_id,)) as cur:
        taken = {row[0] for row in await cur.fetchall()}
    handle, n = base, 2
    while handle in taken:
        handle, n = f"{base}-{n}", n + 1
    return handle


async def create_book(store_id: str, book: dict) -> str:
    book_id = book.get("id") or new_id("fb")
    data = _encode({**book, "id": book_id, "store_id": store_id})
    data.setdefault("created_at", now())
    data.setdefault("updated_at", data["created_at"])
    async with connect() as conn:
        data["handle"] = await _free_handle(conn, store_id, slugify(book.get("handle") or book.get("title") or ""))
        columns = [c for c in _COLUMNS if c in data]
        await conn.execute(
            f"INSERT INTO social_founder_books ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            [data[c] for c in columns],
        )
        await conn.commit()
    return book_id


async def get_book(store_id: str, book_id: str) -> dict | None:
    async with connect() as conn:
        async with conn.execute("SELECT * FROM social_founder_books WHERE store_id=? AND id=?", (store_id, book_id)) as cur:
            row = await cur.fetchone()
    return _row(row) if row else None


async def get_book_by_handle(store_id: str, handle: str) -> dict | None:
    async with connect() as conn:
        async with conn.execute("SELECT * FROM social_founder_books WHERE store_id=? AND handle=?", (store_id, handle)) as cur:
            row = await cur.fetchone()
    return _row(row) if row else None


async def list_books(store_id: str, *, limit: int = 200) -> list[dict]:
    async with connect() as conn:
        async with conn.execute(
            "SELECT * FROM social_founder_books WHERE store_id=? ORDER BY sort, created_at, rowid LIMIT ?",
            (store_id, int(limit)),
        ) as cur:
            rows = await cur.fetchall()
    return [_row(r) for r in rows]


async def update_book(store_id: str, book_id: str, **fields: Any) -> bool:
    data = _encode({k: v for k, v in fields.items() if k not in ("id", "store_id", "created_at", "handle")})
    data = {k: v for k, v in data.items() if k in _COLUMNS}
    if not data:
        return False
    data["updated_at"] = now()
    assignments = ", ".join(f"{k}=?" for k in data)
    async with connect() as conn:
        cur = await conn.execute(
            f"UPDATE social_founder_books SET {assignments} WHERE store_id=? AND id=?", [*data.values(), store_id, book_id],
        )
        await conn.commit()
        return cur.rowcount > 0


async def delete_book(store_id: str, book_id: str) -> bool:
    async with connect() as conn:
        cur = await conn.execute("DELETE FROM social_founder_books WHERE store_id=? AND id=?", (store_id, book_id))
        await conn.commit()
        return cur.rowcount > 0
