"""What the Task Agent's mentions engine needs from the shop: the catalogue with pound and dollar prices, the
shop's own claim check (the one promo text passes), backlink records for SEO Growth, and visits by UTM medium."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db.social_engine import products as product_store
from routes.seo_growth_api import BacklinkRequest, store_backlink
from services.social_engine import markets
from services.social_engine.ai.guard import claim_issues
from services.social_engine.ai.text import find_terms
from services.social_engine.analytics import store_results
from services.social_engine.catalog.normalize import html_to_text
from services.social_engine.context import load_store_context
from services.social_engine.settings import load_settings

from .common import require_api_key, resolve_store_id

logger = logging.getLogger("ai_blog_server.social_engine.mentions")

router = APIRouter(prefix="/api/social-engine/mentions", dependencies=[Depends(require_api_key)])

SUMMARY_CHARS = 400
US_PRICE_BATCH = 50  # products per Shopify price query: the whole catalogue in one query is over its cost limit


@router.get("/catalogue")
async def catalogue(store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    excluded = set((await load_settings(sid)).content.excluded_product_ids)
    rows = [r for r in await product_store.list_products(sid, available_only=True, limit=1000)
            if str(r["product_id"]) not in excluded]
    us_rows = [r for r in rows if "US" in (r.get("markets") or [])]
    usd: dict[str, dict] = {}
    sctx = await load_store_context(sid) if us_rows else None
    for start in range(0, len(us_rows), US_PRICE_BATCH):
        batch = us_rows[start:start + US_PRICE_BATCH]
        try:
            usd.update(await markets.us_prices(sctx, batch))
        except Exception:  # those products are pitched in pounds only; the agent never guesses a dollar price
            logger.warning("mentions.us_prices_failed", exc_info=True, extra={"products": len(batch)})
    products = []
    for r in rows:
        pid = str(r["product_id"])
        prices: dict[str, float] = {}
        if r.get("price_min") and r.get("currency"):
            prices[str(r["currency"])] = float(r["price_min"])
        if (usd.get(pid) or {}).get("price_min"):
            prices["USD"] = float(usd[pid]["price_min"])
        products.append({
            "product_id": pid, "title": r["title"], "url": r.get("url") or "", "type": r.get("product_type") or "",
            "tags": list(r.get("tags") or []), "summary": html_to_text(r.get("description"), max_chars=SUMMARY_CHARS),
            "prices": prices,
        })
    return {"products": products}


class TextRequest(BaseModel):
    store_id: str = ""
    text: str = Field(min_length=1, max_length=20_000)


@router.post("/check-text")
async def check_text(payload: TextRequest) -> dict[str, Any]:
    settings = await load_settings(await resolve_store_id(payload.store_id))
    issues = [i.message for i in claim_issues(payload.text, "", "the pitch", health=settings.guards.health_claim_checks)]
    banned = find_terms(payload.text, settings.captions.banned_terms)
    if banned:
        issues.append(f"Uses banned terms: {', '.join(banned)}")
    return {"ok": not issues, "issues": issues}


class BacklinkBody(BaseModel):
    store_id: str = ""
    id: str = ""
    prospect_url: str
    contact_email: str = ""
    target_url: str = ""
    status: str = "contacted"
    link_url: str = ""
    notes: str = ""


@router.post("/backlink")
async def backlink(payload: BacklinkBody) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    values = payload.model_dump(exclude={"store_id"})
    result = await store_backlink(sid, BacklinkRequest(**values, relationship_type="outreach"))
    return {"id": result["id"]}


@router.get("/visits")
async def visits(store_id: str = "", days: int = 7, mediums: str = "pitch,deal") -> dict[str, Any]:
    clean = [m for m in (store_results._SAFE_VALUE.sub("", part) for part in mediums.split(",")) if m]
    if not clean:
        raise HTTPException(status_code=422, detail="Give at least one utm_medium (letters, digits, _ . -).")
    days = max(1, min(int(days), 365))
    sctx = await load_store_context(await resolve_store_id(store_id))
    listed = ", ".join(f"'{m}'" for m in clean)
    rows = await store_results._query(
        sctx, "FROM sessions SHOW sessions " + store_results._PEOPLE + f"AND utm_medium IN ({listed}) "
        f"GROUP BY utm_medium, utm_source SINCE -{days}d UNTIL today ORDER BY sessions DESC LIMIT 200",
    )
    return {"rows": [{"utm_medium": r.get("utm_medium", ""), "utm_source": r.get("utm_source", ""),
                      "sessions": store_results._int(r.get("sessions"))} for r in rows]}
