"""Mentions engine support routes: the catalogue with GBP/USD prices, the shop's claim check, backlinks, visits."""
from __future__ import annotations

import aiosqlite
import pytest
from fastapi import HTTPException

import db
from db.social_engine import products as product_store
from routes.social_engine import mentions as routes
from services.social_engine.analytics import store_results
from services.social_engine.settings import save_settings


async def _product(pid: str, **changes) -> None:
    await product_store.upsert_product("store_1", {
        "product_id": pid, "gid": f"gid://shopify/Product/{pid}", "handle": f"item-{pid}", "title": f"Item {pid}",
        "description": "<p>A calm <b>evening</b> ritual.</p>", "status": "ACTIVE",
        "url": f"https://bioluxelab.com/products/item-{pid}", "featured_image_url": "", "price_min": 29.99,
        "price_max": 29.99, "currency": "GBP", "available": True, "tags": ["goal-sleep"], "images": [],
        "variants": [], "collections": [], **changes,
    })


@pytest.fixture
def no_us_prices(monkeypatch):
    async def none(sctx, products, **_):
        return {}
    monkeypatch.setattr(routes.markets, "us_prices", none)


@pytest.mark.asyncio
async def test_catalogue_leaves_out_excluded_and_unavailable(se_db, no_us_prices):
    await _product("1")
    await _product("2", available=False)
    await _product("3")
    await save_settings("store_1", {"content": {"excluded_product_ids": ["3"]}})

    rows = (await routes.catalogue(store_id="store_1"))["products"]

    assert [r["product_id"] for r in rows] == ["1"]
    assert rows[0]["prices"] == {"GBP": 29.99}
    assert rows[0]["url"] == "https://bioluxelab.com/products/item-1"
    assert rows[0]["summary"] == "A calm evening ritual."
    assert rows[0]["tags"] == ["goal-sleep"]


@pytest.mark.asyncio
async def test_catalogue_adds_usd_only_for_us_market(se_db, monkeypatch):
    await _product("1")
    await _product("2")
    await product_store.set_product_markets("store_1", {"1": ["GB", "US"], "2": ["GB"]})
    asked: list[str] = []

    async def fake(sctx, products, **_):
        asked.extend(str(p["product_id"]) for p in products)
        return {"1": {"price_min": 39.0, "price_max": 39.0, "compare_at_max": None}}
    monkeypatch.setattr(routes.markets, "us_prices", fake)

    rows = {r["product_id"]: r for r in (await routes.catalogue(store_id="store_1"))["products"]}

    assert asked == ["1"]
    assert rows["1"]["prices"] == {"GBP": 29.99, "USD": 39.0}
    assert rows["2"]["prices"] == {"GBP": 29.99}


@pytest.mark.asyncio
async def test_check_text_flags_claim_and_banned_term(se_db):
    await save_settings("store_1", {"captions": {"banned_terms": ["miracle"]}})

    claim = await routes.check_text(routes.TextRequest(store_id="store_1", text="This cures anxiety."))
    banned = await routes.check_text(routes.TextRequest(store_id="store_1", text="A miracle lamp."))
    clean = await routes.check_text(routes.TextRequest(store_id="store_1", text="A calm evening ritual."))

    assert claim["ok"] is False and claim["issues"]
    assert banned["ok"] is False and any("miracle" in i for i in banned["issues"])
    assert clean == {"ok": True, "issues": []}


@pytest.mark.asyncio
async def test_backlink_saves_outreach_row(se_db):
    result = await routes.backlink(routes.BacklinkBody(
        store_id="store_1", prospect_url="https://www.example.com/gifts", contact_email="ed@example.com",
        target_url="https://bioluxelab.com/products/item-1", status="contacted",
    ))

    async with aiosqlite.connect(db.get_db_path()) as conn:
        conn.row_factory = aiosqlite.Row
        row = await (await conn.execute("SELECT * FROM seo_backlink_prospects WHERE id = ?", (result["id"],))).fetchone()
    assert row["domain"] == "example.com"
    assert row["relationship_type"] == "outreach"
    assert row["status"] == "contacted"

    again = await routes.backlink(routes.BacklinkBody(
        store_id="store_1", id=result["id"], prospect_url="https://www.example.com/gifts", status="won",
        link_url="https://www.example.com/gifts",
    ))
    assert again["id"] == result["id"]


@pytest.mark.asyncio
async def test_visits_query_uses_clean_mediums(se_db, monkeypatch):
    queries: list[str] = []

    async def fake_query(sctx, query):
        queries.append(query)
        return [{"utm_medium": "pitch", "utm_source": "example.com", "sessions": "3"}]

    async def fake_context(store_id):
        return object()
    monkeypatch.setattr(store_results, "_query", fake_query)
    monkeypatch.setattr(routes, "load_store_context", fake_context)

    result = await routes.visits(store_id="store_1", days=7, mediums="pitch,deal")

    assert "utm_medium IN ('pitch', 'deal')" in queries[0]
    assert "SINCE -7d" in queries[0]
    assert result == {"rows": [{"utm_medium": "pitch", "utm_source": "example.com", "sessions": 3}]}
    with pytest.raises(HTTPException) as err:
        await routes.visits(store_id="store_1", days=7, mediums="';")
    assert err.value.status_code == 422


@pytest.mark.asyncio
async def test_us_prices_asked_in_small_batches_and_a_failure_keeps_pounds(se_db, monkeypatch):
    """One Shopify query per batch (a whole-catalogue query costs too much); a failed batch just has no dollars."""
    ids = [str(n) for n in range(1, 2 + routes.US_PRICE_BATCH)]
    for pid in ids:
        await _product(pid)
    await product_store.set_product_markets("store_1", {pid: ["GB", "US"] for pid in ids})
    batches: list[int] = []

    async def fake(sctx, products, **_):
        batches.append(len(products))
        if len(batches) == 2:
            raise RuntimeError("Query cost is too high")
        return {str(p["product_id"]): {"price_min": 39.0} for p in products}

    monkeypatch.setattr(routes.markets, "us_prices", fake)
    rows = {r["product_id"]: r for r in (await routes.catalogue(store_id="store_1"))["products"]}
    assert max(batches) <= routes.US_PRICE_BATCH and len(batches) == 2
    assert sum(1 for r in rows.values() if "USD" in r["prices"]) == routes.US_PRICE_BATCH
    assert all("GBP" in r["prices"] for r in rows.values())
