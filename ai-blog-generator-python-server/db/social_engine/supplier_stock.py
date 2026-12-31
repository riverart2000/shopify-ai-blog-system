"""Supplier stock per product, as last read from DSers."""
from __future__ import annotations

from typing import Iterable

from .connection import connect, dumps, now, rows_to_dicts


async def save_stock(store_id: str, product_id: str, dsers_product_id: str, quantities: dict[str, int],
                     *, listing: str = "", links: dict | None = None) -> None:
    """`links`: as read from DSers now; None keeps the ones stored."""
    async with connect() as conn:
        await conn.execute(
            """INSERT INTO social_supplier_stock
               (store_id, product_id, dsers_product_id, quantities_json, listing, checked_at) VALUES (?,?,?,?,?,?)
               ON CONFLICT(store_id, product_id) DO UPDATE SET dsers_product_id=excluded.dsers_product_id,
               quantities_json=excluded.quantities_json, listing=excluded.listing, checked_at=excluded.checked_at""",
            (store_id, product_id, dsers_product_id, dumps(quantities), listing, now()),
        )
        if links is not None:
            await conn.execute("UPDATE social_supplier_stock SET links_json=?, links_read_at=?, broken_state='' "
                               "WHERE store_id=? AND product_id=?",
                               (dumps(links), now(), store_id, product_id))
        await conn.commit()


async def set_listings(store_id: str, listings: dict[str, str]) -> None:
    async with connect() as conn:
        await conn.executemany("UPDATE social_supplier_stock SET listing=? WHERE store_id=? AND product_id=?",
                               [(listing, store_id, product_id) for product_id, listing in listings.items()])
        await conn.commit()


async def set_fix(store_id: str, product_id: str, fix: dict) -> None:
    async with connect() as conn:
        await conn.execute("UPDATE social_supplier_stock SET fix_json=? WHERE store_id=? AND product_id=?",
                           (dumps(fix), store_id, product_id))
        await conn.commit()


async def set_broken_state(store_id: str, product_id: str, state: str) -> None:
    async with connect() as conn:
        await conn.execute("UPDATE social_supplier_stock SET broken_state=? WHERE store_id=? AND product_id=?",
                           (state, store_id, product_id))
        await conn.commit()


async def set_searched(store_id: str, product_id: str) -> None:
    async with connect() as conn:
        await conn.execute("UPDATE social_supplier_stock SET searched_at=? WHERE store_id=? AND product_id=?",
                           (now(), store_id, product_id))
        await conn.commit()


async def list_stock(store_id: str) -> dict[str, dict]:
    async with connect() as conn:
        async with conn.execute("SELECT * FROM social_supplier_stock WHERE store_id=?", (store_id,)) as cur:
            rows = rows_to_dicts(await cur.fetchall(), {"quantities": {}, "fix": {}, "links": {}})
    return {row["product_id"]: row for row in rows}


async def delete_except(store_id: str, keep: Iterable[str]) -> None:
    gone = set(await list_stock(store_id)) - set(keep)
    async with connect() as conn:
        await conn.executemany("DELETE FROM social_supplier_stock WHERE store_id=? AND product_id=?",
                               [(store_id, product_id) for product_id in gone])
        await conn.commit()
