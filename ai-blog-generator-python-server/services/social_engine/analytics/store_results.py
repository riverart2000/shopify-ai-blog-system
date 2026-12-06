"""What the store got from the posts: visits, add-to-carts, checkouts and sales per product and per post.

Postiz only reports what happened on the network (views, likes). This module asks Shopify what happened
on the store, so the autopilot can favour products people actually put in their basket:

* visits that landed on a product page, or on the product's guide article, and what those visitors did;
* visits that arrived through a post's own tracking link (`utm_content=<post id>`);
* units sold per product.

Only visits Shopify labels as people are counted. The snapshot is kept in engine state and refreshed a few
times a day; product selection reads it through `store_scores`.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import shopify_client
from db.social_engine import observability
from db.social_engine import posts as post_store
from db.social_engine import products as product_store
from db.social_engine.connection import connect

from ..context import load_store_context
from ..models import CONTENT_TYPE_LABELS

logger = logging.getLogger("ai_blog_server.social_engine.analytics")

WINDOW_DAYS = 90
MAX_AGE_SECONDS = 3 * 86400       # a snapshot older than this no longer steers product selection
_STATE_KEY = "store_results:{}"

# How much each kind of result counts towards a product's score. A sale is the goal; an add-to-cart is the
# strongest signal a small store sees every week; a visit alone says little, so it is capped.
POINTS_SALE = 10.0
POINTS_CHECKOUT = 2.0             # on top of the add-to-cart that preceded it
POINTS_CART = 3.0
POINTS_VISIT = 0.2
VISIT_CAP = 15

_PRODUCT_PATH = re.compile(r"/products/([^/?#]+)")
_ARTICLE_PATH = re.compile(r"(/blogs/[^/?#]+/[^/?#]+)")
_PRODUCT_URL = re.compile(r"Product URL:\s*https?://[^\s]+/products/([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)
_SAFE_VALUE = re.compile(r"[^A-Za-z0-9_.-]")
_PEOPLE = "WHERE human_or_bot_session = 'human' "
_SHOW = "SHOW sessions, sessions_with_cart_additions, sessions_that_reached_checkout, sessions_that_completed_checkout "
_COUNTS = ("visits", "carts", "checkouts", "purchases")


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _counts(row: dict) -> dict[str, int]:
    return {
        "visits": _int(row.get("sessions")),
        "carts": _int(row.get("sessions_with_cart_additions")),
        "checkouts": _int(row.get("sessions_that_reached_checkout")),
        "purchases": _int(row.get("sessions_that_completed_checkout")),
    }


def _add(total: dict, extra: dict) -> None:
    for key in _COUNTS:
        total[key] = total.get(key, 0) + extra.get(key, 0)


def product_handle(path: str) -> str:
    match = _PRODUCT_PATH.search(unquote(str(path or "")).lower())
    return match.group(1) if match else ""


def article_path(value: str) -> str:
    """'/en-gb/blogs/guides/my-post?x=1' and a full URL both become '/blogs/guides/my-post'."""
    match = _ARTICLE_PATH.search(unquote(urlsplit(str(value or "")).path or str(value or "")).lower())
    return match.group(1) if match else ""


def points(row: dict) -> float:
    sold = max(_int(row.get("purchases")), _int(row.get("orders")))
    return round(
        POINTS_SALE * sold + POINTS_CART * _int(row.get("carts")) + POINTS_CHECKOUT * _int(row.get("checkouts"))
        + POINTS_VISIT * min(_int(row.get("visits")), VISIT_CAP), 2)


async def _guide_products(store_id: str) -> dict[str, set[str]]:
    """Guide article path → handles of the products it was written about (recorded when it was published)."""
    result: dict[str, set[str]] = {}
    async with connect() as conn:
        async with conn.execute(
            "SELECT article_url, prompt_text FROM generations WHERE store_id=? AND status='published' "
            "AND article_url IS NOT NULL", (store_id,),
        ) as cur:
            rows = await cur.fetchall()
    for row in rows:
        path = article_path(row["article_url"] or "")
        match = _PRODUCT_URL.search(row["prompt_text"] or "")
        if path and match:
            result.setdefault(path, set()).add(match.group(1).lower())
    # A guide pointed at a replacement product (services/guide_repoint) counts for that product from then on.
    from services.guide_repoint import repoints

    for path, handle in (await repoints(store_id)).items():
        result[path] = {handle}
    return result


async def _query(sctx, query: str) -> list[dict]:
    return await shopify_client.run_shopifyql_query(sctx.store_config, query)


def paid_medium(settings) -> str:
    """The utm_medium the ad shortlist's links carry."""
    return _SAFE_VALUE.sub("", settings.ads.utm_medium or "")


async def query_product_rows(sctx, window: str) -> tuple[list[dict], list[dict]]:
    """(sessions by landing page, sales by product) for a ShopifyQL date window such as 'SINCE -28d'."""
    landing = await _query(sctx, "FROM sessions " + _SHOW + _PEOPLE + f"GROUP BY landing_page_path {window} "
                           "ORDER BY sessions DESC LIMIT 1000")
    try:
        sales = await _query(sctx, f"FROM sales SHOW orders, net_items_sold GROUP BY product_id {window} "
                             "ORDER BY orders DESC LIMIT 1000")
    except Exception as exc:
        logger.warning("Store results: sales per product unavailable: %s", exc, extra={"store_id": sctx.store_id})
        sales = []
    return landing, sales


async def query_paid_rows(sctx, window: str) -> list[dict]:
    """Paid visits by network and utm_content; [] when there is no ad medium or Shopify cannot say."""
    medium = paid_medium(sctx.settings)
    if not medium:
        return []
    try:
        return await _query(sctx, "FROM sessions " + _SHOW + _PEOPLE + f"AND utm_medium = '{medium}' "
                            f"GROUP BY utm_source, utm_content {window} ORDER BY sessions DESC LIMIT 1000")
    except Exception as exc:  # optional, like the posts' own tracking links
        logger.warning("Store results: paid visits per ad unavailable: %s", exc, extra={"store_id": sctx.store_id})
        return []


async def ad_results(store_id: str, rows: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """Paid visits split into the autopilot videos whose shortlist link was used (utm_content = post id),
    best first, and the rest (ads run with other links)."""
    ads: dict[str, dict] = {}
    untagged = dict.fromkeys(_COUNTS, 0)
    for row in rows:
        post_id, counts = str(row.get("utm_content") or ""), _counts(row)
        post = await post_store.get_post(store_id, post_id, with_children=False) if post_id.startswith("post_") else None
        if not post:
            _add(untagged, counts)
            continue
        _add(ads.setdefault(post_id, {
            "post_id": post_id, "title": post.get("title", ""), "angle": post.get("angle") or "",
            "content_type": post.get("content_type", ""), "product_ids": [str(p) for p in post.get("product_ids") or []],
            **dict.fromkeys(_COUNTS, 0)}), counts)
    return sorted(ads.values(), key=lambda ad: (-points(ad), -ad["visits"], ad["title"])), untagged


async def product_results(store_id: str, landing: list[dict], sales: list[dict]) -> tuple[dict[str, dict], list[dict]]:
    """(product id → visits, carts, checkouts, purchases, orders, units, for products on sale now; guide rows).
    A visit to a product's page or to its guide article counts for the product."""
    catalogue = await product_store.list_products(store_id, limit=1000)   # on sale now
    by_handle = {str(p.get("handle") or "").lower(): p for p in catalogue if p.get("handle")}
    async with connect() as conn:  # every product ever synced, to name the ones that have since been removed
        async with conn.execute("SELECT handle, title FROM social_products WHERE store_id=?", (store_id,)) as cur:
            known_titles = {str(row["handle"]).lower(): row["title"] for row in await cur.fetchall()}
    guides = await _guide_products(store_id)
    products: dict[str, dict] = {}

    def entry(product: dict) -> dict:
        pid = str(product["product_id"])
        return products.setdefault(pid, {
            "product_id": pid, "title": product.get("title", ""), "handle": product.get("handle", ""),
            "visits": 0, "carts": 0, "checkouts": 0, "purchases": 0, "guide_visits": 0, "post_visits": 0,
            "orders": 0, "units": 0,
        })

    guide_rows: list[dict] = []
    for row in landing:
        path, counts = str(row.get("landing_page_path") or ""), _counts(row)
        handle = product_handle(path)
        if handle:
            if handle in by_handle:
                _add(entry(by_handle[handle]), counts)
            continue
        guide = article_path(path)
        handles = sorted(guides.get(guide, ())) if guide else []
        if not handles:
            continue
        owners = [by_handle[h] for h in handles if h in by_handle]
        for owner in owners:
            item = entry(owner)
            _add(item, counts)
            item["guide_visits"] += counts["visits"]
        # A guide whose product has been removed still brings visitors, but they have nothing to buy.
        guide_rows.append({
            "path": guide, "on_sale": bool(owners),
            "products": [o.get("title", "") for o in owners] or [known_titles.get(h) or h for h in handles],
            **counts,
        })

    by_id = {str(p["product_id"]): p for p in catalogue}
    for row in sales:
        product = by_id.get(str(row.get("product_id") or ""))
        if product:
            item = entry(product)
            item["orders"] += _int(row.get("orders"))
            item["units"] += _int(row.get("net_items_sold"))
    for item in products.values():
        item["points"] = points(item)
    return products, guide_rows


async def collect_store_results(store_id: str, *, days: int = WINDOW_DAYS) -> dict[str, Any]:
    """Ask Shopify for the last `days` days and store the snapshot. Raises if Shopify cannot be read."""
    sctx = await load_store_context(store_id)
    since = f"SINCE -{int(days)}d"
    medium = _SAFE_VALUE.sub("", sctx.settings.utm.medium or "social") or "social"

    landing, sales = await query_product_rows(sctx, since)
    totals_rows = await _query(sctx, "FROM sessions " + _SHOW + _PEOPLE + since)
    try:
        tracked = await _query(sctx, "FROM sessions " + _SHOW + _PEOPLE + f"AND utm_medium = '{medium}' "
                               f"GROUP BY utm_source, utm_content {since} ORDER BY sessions DESC LIMIT 1000")
    except Exception as exc:  # tracking links are optional; the product figures do not depend on them
        logger.warning("Store results: visits per post unavailable: %s", exc, extra={"store_id": store_id})
        tracked = []
    ads, ads_untagged = await ad_results(store_id, await query_paid_rows(sctx, since))
    products, guide_rows = await product_results(store_id, landing, sales)

    posts: list[dict] = []
    by_network: dict[str, dict] = {}
    by_type: dict[str, dict] = {}
    post_totals = dict.fromkeys(_COUNTS, 0)
    for row in tracked:
        post_id, counts = str(row.get("utm_content") or ""), _counts(row)
        post = await post_store.get_post(store_id, post_id, with_children=False) if post_id.startswith("post_") else None
        if not post:
            continue  # the bio link, a shop feed or someone else's link: not one of our posts
        network = str(row.get("utm_source") or "unknown").lower()
        _add(post_totals, counts)
        _add(by_network.setdefault(network, {"network": network, **dict.fromkeys(_COUNTS, 0)}), counts)
        content_type = str(post.get("content_type") or "")
        _add(by_type.setdefault(content_type, {
            "content_type": content_type, "label": CONTENT_TYPE_LABELS.get(content_type, content_type),
            **dict.fromkeys(_COUNTS, 0)}), counts)
        posts.append({"post_id": post_id, "title": post.get("title", ""), "content_type": content_type,
                      "network": network, **counts})
        for pid in post.get("product_ids") or []:
            if str(pid) in products:  # already counted as visits to its page; kept to show where they came from
                products[str(pid)]["post_visits"] += counts["visits"]

    top = max((item["points"] for item in products.values()), default=0.0)
    for item in products.values():
        item["score"] = round(item["points"] / top, 3) if top > 0 else 0.0
    ranked = sorted(products.values(), key=lambda item: (-item["points"], -item["visits"], item["title"]))

    snapshot = {
        "days": int(days), "generated_at": int(time.time()), "medium": medium,
        "store": _counts(totals_rows[0]) if totals_rows else dict.fromkeys(_COUNTS, 0),
        "from_posts": post_totals,
        "products": [item for item in ranked if item["points"] > 0 or item["orders"]][:200],
        "guides": sorted(guide_rows, key=lambda g: (-g["carts"], -g["visits"]))[:20],
        "posts": sorted(posts, key=lambda p: (-p["carts"], -p["visits"]))[:50],
        "by_network": sorted(by_network.values(), key=lambda r: -r["visits"]),
        "by_content_type": sorted(by_type.values(), key=lambda r: -r["visits"]),
        "ads": ads[:20],
        "ads_untagged": ads_untagged,
    }
    await observability.set_state(_STATE_KEY.format(store_id), snapshot)
    return {"products": len(snapshot["products"]), "posts": len(posts), "store": snapshot["store"],
            "from_posts": post_totals}


async def store_results(store_id: str) -> dict[str, Any] | None:
    """The latest snapshot, or None when Shopify has not been read yet."""
    snapshot = await observability.get_state(_STATE_KEY.format(store_id))
    return snapshot if isinstance(snapshot, dict) and snapshot.get("generated_at") else None


async def store_scores(store_id: str) -> dict[str, dict]:
    """Product id → its store results (with `score` 0–1) from a recent snapshot; {} when there is none."""
    snapshot = await store_results(store_id)
    if not snapshot or time.time() - int(snapshot["generated_at"]) > MAX_AGE_SECONDS:
        return {}
    return {str(item["product_id"]): item for item in snapshot.get("products") or [] if item.get("score")}


def summary_for_planning(scores: dict[str, dict], *, limit: int = 8) -> list[dict]:
    """The few products with real store results, in the words the planning prompt uses."""
    ranked = sorted(scores.values(), key=lambda item: -float(item.get("score") or 0))[:limit]
    return [{"id": item["product_id"], "store_visits": item["visits"], "added_to_cart": item["carts"],
             "reached_checkout": item["checkouts"], "sold": max(item["purchases"], item["orders"])}
            for item in ranked]


def ads_for_planning(snapshot: dict | None, *, limit: int = 5) -> list[dict]:
    """Autopilot videos that ran as paid ads, with what each brought, so planning can reuse the angles
    that sold. [] without a recent snapshot."""
    if not snapshot or time.time() - int(snapshot.get("generated_at") or 0) > MAX_AGE_SECONDS:
        return []
    return [{"angle": ad["angle"] or ad["title"], "content_type": ad["content_type"], "ad_visits": ad["visits"],
             "added_to_cart": ad["carts"], "sold": ad["purchases"]}
            for ad in snapshot.get("ads") or [] if ad.get("visits")][:limit]
