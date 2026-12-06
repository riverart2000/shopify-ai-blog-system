"""The Monday note: last week against the week before, read from Shopify, ending with up to three actions.

Every number comes from Shopify (sessions and sales); none is estimated by a model. A small shop sees a few
carts a week, so 2 against 4 is ordinary ups and downs: a change is only called when it is bigger than that
(`notable`), and the note says so instead of chasing noise.

The actions, closest to money first:
1. the checkout, when many reach it and few buy;
2. feature the products that did best in the shop: the one action the autopilot carries out itself, after
   the owner presses Confirm in Telegram (`apply_action` → `active_focus`, read by campaign planning);
3. the paid ads: which shortlisted video sold, or that the ads ran without the shortlist link;
4. a product page that gets visits but no carts.
Channels are never proposed for switching off: the owner decided that.
"""
from __future__ import annotations

import html
import math
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from db.social_engine import observability

from ..activity import record
from ..context import load_store_context
from ..errors import NotFoundError, ValidationError
from .store_results import (
    _COUNTS, _PEOPLE, _SHOW, _add, _counts, _int, _query, ad_results, paid_medium, points,
    product_results, query_paid_rows, query_product_rows,
)

_REVIEW_KEY = "weekly_review:{}"     # engine state: the last note's actions, so a Confirm can find its action
_FOCUS_KEY = "weekly_focus:{}"       # engine state: products the owner chose to feature, and until when
THIS_WEEK = "SINCE -7d UNTIL -1d"    # the last seven whole days
LAST_WEEK = "SINCE -14d UNTIL -8d"
_STEPS = (("visits", "visits", "visit"), ("carts", "carts", "cart"), ("checkouts", "checkouts", "checkout"),
          ("purchases", "sales", "sale"))


def notable(this: int, last: int, *, min_count: int, z: float) -> bool:
    """Is the change bigger than ordinary week-to-week ups and downs? Counts of visitors who do something
    vary by about √n, so the difference of two weeks varies by about √(this + last)."""
    return max(this, last) >= min_count and abs(this - last) >= z * math.sqrt(this + last)


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _funnel(counts: dict[str, int]) -> str:
    return " → ".join(_plural(int(counts.get(key, 0)), one, many) for key, many, one in _STEPS)


def _source(medium: str, *, paid: str, own: str) -> str:
    if medium and medium == paid:
        return "Paid ads"
    if medium and medium == own:
        return "Autopilot posts"
    return "Search, direct and other links"


def _by_source(rows: list[dict], *, paid: str, own: str) -> dict[str, dict[str, int]]:
    sources: dict[str, dict[str, int]] = {}
    for row in rows:
        name = _source(str(row.get("utm_medium") or "").lower(), paid=paid, own=own)
        _add(sources.setdefault(name, dict.fromkeys(_COUNTS, 0)), _counts(row))
    return sources


def _total(sources: dict[str, dict[str, int]]) -> dict[str, int]:
    total = dict.fromkeys(_COUNTS, 0)
    for counts in sources.values():
        _add(total, counts)
    return total


def _sales(rows: list[dict]) -> tuple[int, float]:
    row = rows[0] if rows else {}
    try:
        amount = float(row.get("net_sales") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    return _int(row.get("orders")), amount


def _title(item: dict) -> str:
    return html.unescape(str(item.get("title") or ""))   # Shopify titles arrive HTML-escaped ("&amp;")


def _names(items: list[dict]) -> str:
    titles = [f"“{_title(item)}”" for item in items]
    return titles[0] if len(titles) == 1 else ", ".join(titles[:-1]) + " and " + titles[-1]


def _actions(*, week: str, days: int, review, window: dict[str, int], products: dict[str, dict],
             ads: list[dict], untagged: dict[str, int]) -> list[dict]:
    actions: list[dict] = []

    def todo(kind: str, text: str, **extra: Any) -> None:
        actions.append({"id": f"{week}:{kind}", "kind": kind, "executable": False, "text": text, **extra})

    if window["checkouts"] >= review.min_count and window["purchases"] < review.checkout_buy_share * window["checkouts"]:
        todo("checkout", f"Check the checkout on your phone. In the last {days} days {window['checkouts']} visits "
                         f"reached it and {window['purchases']} bought. Look at what it shows for delivery cost, "
                         "delivery time and ways to pay.")

    best = sorted((p for p in products.values() if p["carts"] or p["purchases"] or p["orders"]),   # visits alone: no
                  key=lambda p: (-p["points"], -p["visits"], p["title"]))[: review.focus_products]
    if best:
        why = {p["product_id"]: f"{_plural(p['visits'], 'visit', 'visits')}, {_plural(p['carts'], 'cart', 'carts')}, "
                                f"{max(p['purchases'], p['orders'])} sold in the last {days} days" for p in best}
        actions.append({
            "id": f"{week}:focus", "kind": "focus_products", "executable": True,
            "text": f"Feature {'this product' if len(best) == 1 else 'these products'} in next week's posts. "
                    f"They did best in the shop in the last {days} days:\n"
                    + "\n".join(f"   • {_title(p)}: {why[p['product_id']].rsplit(' in the last', 1)[0]}" for p in best),
            "products": [{"product_id": p["product_id"], "title": _title(p), "why": why[p["product_id"]]} for p in best],
        })

    sold = [ad for ad in ads if ad["carts"] or ad["purchases"]]
    idle = [ad for ad in ads if ad["visits"] >= review.min_count and not ad["carts"]]
    if sold:
        ad = sold[0]
        todo("ads", f"Keep the budget on the ad for “{_title(ad)}”: {_funnel(ad)} in {days} days.")
    elif idle:
        ad = idle[0]
        todo("ads", f"Swap the ad for “{_title(ad)}” for one from this week's shortlist: "
                    f"{_plural(ad['visits'], 'visit', 'visits')} and no cart in {days} days.")
    elif untagged["visits"] and not ads:
        todo("ads", f"Your paid ads brought {_funnel(untagged)} in {days} days, but without the shortlist link, so "
                    "nobody can tell which video worked. When you run a shortlisted video, paste the link from the "
                    "shortlist message.")

    pages = sorted((p for p in products.values() if p["visits"] >= review.page_min_visits and not p["carts"]),
                   key=lambda p: (-p["visits"], p["title"]))
    if pages:
        page = pages[0]
        todo("page", f"“{_title(page)}” had {page['visits']} visits and no cart in {days} days. Check its price, "
                     "photos and delivery time against shops selling the same thing.")
    return actions[:3]


async def weekly_review(store_id: str) -> dict[str, Any]:
    """Read Shopify, write the note and keep its actions for `apply_action`. Raises if Shopify cannot be read."""
    sctx = await load_store_context(store_id)
    settings, review = sctx.settings, sctx.settings.review
    zone = ZoneInfo(settings.schedule.timezone)
    paid, own = paid_medium(settings), (settings.utm.medium or "").lower()
    days = review.lookback_days
    window = f"SINCE -{days}d UNTIL -1d"

    show = "FROM sessions " + _SHOW + _PEOPLE
    this = _by_source(await _query(sctx, show + f"GROUP BY utm_medium {THIS_WEEK}"), paid=paid, own=own)
    last = _by_source(await _query(sctx, show + f"GROUP BY utm_medium {LAST_WEEK}"), paid=paid, own=own)
    this_orders, this_money = _sales(await _query(sctx, f"FROM sales SHOW orders, net_sales {THIS_WEEK}"))
    last_orders, last_money = _sales(await _query(sctx, f"FROM sales SHOW orders, net_sales {LAST_WEEK}"))
    window_rows = await _query(sctx, show + window)
    window_counts = _counts(window_rows[0]) if window_rows else dict.fromkeys(_COUNTS, 0)
    products, _ = await product_results(store_id, *await query_product_rows(sctx, window))
    ads, untagged = await ad_results(store_id, await query_paid_rows(sctx, window))

    today = datetime.now(zone).date()
    week = f"{today:%G-W%V}"
    first, end = today - timedelta(days=7), today - timedelta(days=1)
    this_total, last_total = _total(this), _total(last)
    symbol = settings.brand.currency_symbol
    lines = [
        f"📊 Your week: {first:%a %-d %b} to {end:%a %-d %b}, against the week before (in brackets)",
        "",
        "Shop: " + " → ".join(f"{_plural(this_total[key], one, many)} ({last_total[key]})" for key, many, one in _STEPS),
        f"Orders: {this_orders} for {symbol}{this_money:,.2f} ({last_orders} for {symbol}{last_money:,.2f})",
    ]
    changes = [
        f"{many.capitalize()} {'rose' if this_total[key] > last_total[key] else 'fell'}: {this_total[key]} against "
        f"{last_total[key]}, more than ordinary ups and downs."
        for key, many, _ in _STEPS
        if notable(this_total[key], last_total[key], min_count=review.min_count, z=review.noise_z)
    ]
    lines += changes or ["No change is bigger than ordinary week-to-week ups and downs."]
    lines += ["", "Where visits came from:"]
    for name in sorted(set(this) | set(last), key=lambda n: (-this.get(n, {}).get("visits", 0), n)):
        now_counts, before = this.get(name) or dict.fromkeys(_COUNTS, 0), last.get(name) or dict.fromkeys(_COUNTS, 0)
        lines.append(f"• {name}: {_funnel(now_counts)} (week before: "
                     + " → ".join(str(before[key]) for key, _, _ in _STEPS) + ")")

    actions = _actions(week=week, days=days, review=review, window=window_counts, products=products,
                       ads=ads, untagged=untagged)
    if actions:
        lines += ["", "To do this week:"]
        lines += [f"{number}. {action['text']}" + ("\n   Tap Confirm below and the autopilot does it."
                                                     if action["executable"] else "")
                  for number, action in enumerate(actions, 1)]
    await observability.set_state(_REVIEW_KEY.format(store_id),
                                  {"week": week, "generated_at": int(time.time()), "actions": actions})
    return {"week": week, "text": "\n".join(lines), "actions": actions,
            "this_week": this_total, "last_week": last_total, "window": window_counts}


async def apply_action(store_id: str, action_id: str) -> dict[str, Any]:
    """Carry out one of the last note's actions (only the ones the autopilot can do itself)."""
    saved = await observability.get_state(_REVIEW_KEY.format(store_id)) or {}
    action = next((a for a in saved.get("actions") or [] if a.get("id") == action_id), None)
    if action is None:
        raise NotFoundError("That action is from an older weekly note.")
    if not action.get("executable") or action.get("kind") != "focus_products":
        raise ValidationError("That one is for you to do; the autopilot can't do it.")
    sctx = await load_store_context(store_id)
    until = int(time.time()) + sctx.settings.review.focus_days * 86400
    await observability.set_state(_FOCUS_KEY.format(store_id),
                                  {"products": action["products"], "until": until, "action_id": action_id})
    ends = datetime.fromtimestamp(until, ZoneInfo(sctx.settings.schedule.timezone)).strftime("%a %-d %b")
    message = f"Posts planned until {ends} will feature {_names(action['products'])}."
    await record(store_id, "review", action_id, message, level="info", stage="weekly_review")
    return {"ok": True, "message": message, "until": until}


async def active_focus(store_id: str) -> list[dict]:
    """The products the owner chose to feature, while the choice lasts; [] otherwise."""
    focus = await observability.get_state(_FOCUS_KEY.format(store_id)) or {}
    return list(focus.get("products") or []) if int(focus.get("until") or 0) > time.time() else []
