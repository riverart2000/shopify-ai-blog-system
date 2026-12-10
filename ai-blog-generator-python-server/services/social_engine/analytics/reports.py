"""Analytics roll-ups for the dashboard: per product, template, channel,
content type, campaign and hour — our differentiator over plain Postiz/Outfy."""
from __future__ import annotations

import time
from typing import Any

from db.social_engine import config_store
from db.social_engine import posts as post_store
from db.social_engine import products as product_store

from ..models import CONTENT_TYPE_LABELS

_DIMENSIONS = ("product", "template", "channel", "content_type", "campaign", "hour")


def _rate(row: dict) -> float:
    reach = float(row.get("impressions") or 0) or float(row.get("views") or 0) or float(row.get("reach") or 0)
    engaged = float(row.get("engagement") or 0) or sum(
        float(row.get(k) or 0) for k in ("likes", "comments", "shares", "saves", "clicks"))
    return round(engaged / reach * 100, 2) if reach else 0.0


async def performance_report(store_id: str, *, days: int = 30) -> dict[str, Any]:
    since = int(time.time()) - days * 86400 if days else None
    report: dict[str, Any] = {"days": days, "generated_at": int(time.time())}
    for dimension in _DIMENSIONS:
        rows = await post_store.metric_rollup(store_id, group_by=dimension, since=since, limit=50)
        for row in rows:
            row["engagement_rate"] = _rate(row)
        report[dimension] = rows

    # Human-readable labels.
    product_ids = [str(r["dimension"]) for r in report["product"]]
    products = {p["product_id"]: p for p in await product_store.get_products(store_id, product_ids)}
    for row in report["product"]:
        product = products.get(str(row["dimension"]))
        row["label"] = product["title"] if product else f"Product {row['dimension']}"
        row["handle"] = product.get("handle", "") if product else ""
    channels = {c["channel_id"]: c for c in await config_store.list_channels(store_id)}
    for row in report["channel"]:
        channel = channels.get(str(row["dimension"]))
        row["label"] = f"{channel['name']} ({channel['provider']})" if channel else str(row["dimension"])
    campaigns = {c["id"]: c for c in await config_store.list_campaigns(store_id)}
    for row in report["campaign"]:
        campaign = campaigns.get(str(row["dimension"]))
        row["label"] = campaign["name"] if campaign else ("Studio / manual" if not row["dimension"] else str(row["dimension"]))
    for row in report["content_type"]:
        row["label"] = CONTENT_TYPE_LABELS.get(str(row["dimension"]), str(row["dimension"]))
    for row in report["template"]:
        row["label"] = str(row["dimension"] or "—")
    for row in report["hour"]:
        row["label"] = f"{int(row['dimension']):02d}:00" if row["dimension"] is not None else "—"

    top = await post_store.top_posts(store_id, since=since, limit=10)
    for row in top:
        row["engagement_rate"] = _rate(row)
    report["top_posts"] = top
    totals: dict[str, float] = {}
    for row in report["channel"]:
        for key in ("impressions", "reach", "views", "likes", "comments", "shares", "saves", "clicks", "engagement"):
            totals[key] = totals.get(key, 0) + float(row.get(key) or 0)
    totals["engagement_rate"] = _rate(totals)
    report["totals"] = totals
    return report


def _sold_in(products: list[dict]) -> str:
    """Where the advertised product can be bought, so the ad targets the right country ("" = not known)."""
    from ..markets import post_market_for

    if not products or all(p.get("markets") is None for p in products):
        return ""
    return {"GB": "UK only", "US": "US only", "both": "UK & US"}.get(post_market_for(products) or "", "")


async def ad_candidates(store_id: str) -> dict[str, Any]:
    """The most-watched recent videos, each with what a paid ad needs: the file, the text and a link whose
    visits and sales Shopify reports under the ad medium and this post's id."""
    from ..ai.text import plain_from_markup
    from ..models import VIDEO_CONTENT_TYPES
    from ..settings import load_settings
    from ..utm import tracked_url

    settings = await load_settings(store_id)
    ads = settings.ads
    rows = await post_store.most_watched_posts(
        store_id, content_types=VIDEO_CONTENT_TYPES, since=int(time.time()) - ads.window_days * 86400,
        limit=ads.shortlist_size * 3,   # spare ones, for whoever skips videos already shortlisted
    )
    paid = settings.utm.model_copy(update={"medium": ads.utm_medium})
    candidates: list[dict[str, Any]] = []
    advertised: set[str] = set()   # one video per product page: the most-watched one
    for row in rows:
        post = await post_store.get_post(store_id, row["post_id"])
        video = next((m for m in post["media"] if m["kind"] == "video"), None) if post else None
        page = post["link_url"].split("?")[0] if post else ""
        if not video or not page or page in advertised:
            continue
        advertised.add(page)
        published = next((t for t in post["targets"] if t["provider"] == ads.network and t.get("release_url")), {})
        products = await product_store.get_products(store_id, post.get("product_ids") or [])
        candidates.append({
            "post_id": post["id"], "title": post["title"], "watched": int(row["watched"]),
            "sold_in": _sold_in(products),
            "video_asset_id": video["id"], "text": plain_from_markup(post["base_caption"]), "post_url": published.get("release_url", ""),
            "link": tracked_url(post["link_url"], provider=ads.network, campaign=ads.utm_campaign,
                                content=post["id"], settings=paid),
        })
    return {"size": ads.shortlist_size, "days": ads.window_days, "candidates": candidates}


async def learned_weights(store_id: str, *, days: int = 60, min_targets: int = 3) -> dict[str, Any]:
    """Engagement-rate weights per content type and best hours (feeds Gemma's planning)."""
    since = int(time.time()) - days * 86400
    by_type = await post_store.metric_rollup(store_id, group_by="content_type", since=since)
    by_hour = await post_store.metric_rollup(store_id, group_by="hour", since=since)
    weights = {str(r["dimension"]): _rate(r) for r in by_type if int(r.get("targets") or 0) >= min_targets}
    hours = sorted(
        (r for r in by_hour if int(r.get("targets") or 0) >= min_targets and r["dimension"] is not None),
        key=_rate, reverse=True,
    )
    return {"content_type_rates": weights, "best_hours": [int(r["dimension"]) for r in hours[:4]]}
