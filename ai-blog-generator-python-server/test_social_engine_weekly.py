"""The Monday note: last week against the week before, only real changes called, actions closest to money
first, and the one action the autopilot carries out (featuring products) reaching campaign planning."""
from __future__ import annotations

import time

import pytest

import shopify_client
from db.social_engine import observability
from db.social_engine import posts as post_store
from db.social_engine import products as product_store
from services.social_engine.analytics import store_results as sr
from services.social_engine.analytics import weekly
from services.social_engine.errors import NotFoundError, ValidationError


def _row(sessions, carts=0, checkouts=0, bought=0, **dims):
    return {**dims, "sessions": str(sessions), "sessions_with_cart_additions": str(carts),
            "sessions_that_reached_checkout": str(checkouts), "sessions_that_completed_checkout": str(bought)}


async def _product(store_id: str, pid: str, handle: str, title: str) -> None:
    await product_store.upsert_product(store_id, {
        "product_id": pid, "title": title, "handle": handle, "url": f"https://bioluxelab.com/products/{handle}",
        "price_min": 20, "price_max": 20, "available": True, "status": "ACTIVE",
        "published_at": "2026-01-01T00:00:00Z", "shopify_created_at": "2026-01-01T00:00:00Z",
    })


@pytest.fixture
def shopify(monkeypatch):
    """ShopifyQL answered from canned rows, chosen by what the query asks for."""
    state = {
        "this": [_row(57, 3, 4, 0), _row(9, 2, 1, 1, utm_medium="paid"), _row(1, utm_medium="social")],
        "last": [_row(42, 1, 1, 0), _row(10, 1, 1, 1, utm_medium="paid")],
        "sales_this": [{"orders": "1", "net_sales": "21.92"}], "sales_last": [{"orders": "1", "net_sales": "12.26"}],
        "window": [_row(200, 12, 10, 2)], "landing": [], "product_sales": [], "paid": [],
    }

    async def fake(store, query):
        if "FROM sales" in query:
            if "GROUP BY product_id" in query:
                return state["product_sales"]
            return state["sales_this"] if "-7d" in query else state["sales_last"]
        if "utm_medium = 'paid'" in query:
            return state["paid"]
        if "landing_page_path" in query:
            return state["landing"]
        if "GROUP BY utm_medium" in query:
            return state["this"] if "SINCE -7d" in query else state["last"]
        return state["window"]

    monkeypatch.setattr(shopify_client, "run_shopifyql_query", fake)
    return state


def test_only_changes_beyond_ordinary_ups_and_downs_are_called():
    assert not weekly.notable(2, 4, min_count=5, z=2.0)      # a small shop's normal week
    assert not weekly.notable(9, 4, min_count=5, z=2.0)      # 5 apart, but √13·2 ≈ 7
    assert weekly.notable(20, 5, min_count=5, z=2.0)
    assert not weekly.notable(4, 0, min_count=5, z=2.0)      # too few to call either way


@pytest.mark.asyncio
async def test_the_note_compares_the_weeks_and_ends_with_actions_closest_to_money_first(se_db, shopify):
    await _product(se_db, "1", "mask", "Gel Mask")
    await _product(se_db, "2", "bowl", "Singing Bowl &amp; Co")      # as Shopify sends it
    await _product(se_db, "3", "mat", "Yoga Mat")
    shopify["landing"] = [_row(21, landing_page_path="/products/mask"), _row(8, 3, 2, 1, landing_page_path="/products/bowl"),
                          _row(5, 1, landing_page_path="/products/mat")]
    shopify["product_sales"] = [{"product_id": "2", "orders": "1", "net_items_sold": "1"}]
    shopify["paid"] = [_row(14, 1, 1, 1, utm_source="facebook", utm_content="52588757906269")]   # not a shortlist link

    review = await weekly.weekly_review(se_db)
    text = review["text"]
    assert "Shop: 67 visits (52) → 5 carts (2) → 5 checkouts (2) → 1 sale (1)" in text
    assert "Orders: 1 for £21.92 (1 for £12.26)" in text
    assert "No change is bigger than ordinary week-to-week ups and downs." in text
    assert "• Search, direct and other links: 57 visits → 3 carts → 4 checkouts → 0 sales (week before: 42 → 1 → 1 → 0)" in text
    assert "• Paid ads: 9 visits → 2 carts → 1 checkout → 1 sale" in text
    assert "• Autopilot posts: 1 visit → 0 carts → 0 checkouts → 0 sales (week before: 0 → 0 → 0 → 0)" in text

    kinds = [a["kind"] for a in review["actions"]]
    assert kinds == ["checkout", "focus_products", "ads"]            # the product page is fourth: left out
    checkout, focus, ads = review["actions"]
    assert "10 visits reached it and 2 bought" in checkout["text"] and not checkout["executable"]
    assert focus["executable"] and [p["product_id"] for p in focus["products"]] == ["2", "3"]
    assert focus["text"] == ("Feature these products in next week's posts. They did best in the shop in the last 28 days:\n"
                             "   • Singing Bowl & Co: 8 visits, 3 carts, 1 sold\n   • Yoga Mat: 5 visits, 1 cart, 0 sold")
    assert "without the shortlist link" in ads["text"] and "14 visits → 1 cart → 1 checkout → 1 sale" in ads["text"]
    assert "1. Check the checkout" in text and "Tap Confirm below" in text

    with pytest.raises(ValidationError):
        await weekly.apply_action(se_db, checkout["id"])         # for the owner to do
    with pytest.raises(NotFoundError):
        await weekly.apply_action(se_db, "2020-W01:focus")
    assert await weekly.active_focus(se_db) == []
    result = await weekly.apply_action(se_db, focus["id"])
    assert "“Singing Bowl & Co” and “Yoga Mat”" in result["message"]
    assert [p["product_id"] for p in await weekly.active_focus(se_db)] == ["2", "3"]

    state = await observability.get_state(f"weekly_focus:{se_db}")
    await observability.set_state(f"weekly_focus:{se_db}", {**state, "until": int(time.time()) - 1})
    assert await weekly.active_focus(se_db) == []                    # a week later the choice ends


@pytest.mark.asyncio
async def test_real_changes_are_called_and_a_shortlisted_ad_that_sold_is_named(se_db, shopify):
    post_id, _ = await post_store.create_post(se_db, {
        "content_type": "product_video", "product_ids": ["2"], "title": "Singing Bowl", "angle": "The noisy flat",
        "dedupe_key": "k1"})
    shopify["this"] = [_row(80, 9, 4, 2)]
    shopify["last"] = [_row(40, 2, 1, 0)]
    shopify["window"] = [_row(200, 12, 4, 2)]                       # too few checkouts to judge the checkout
    shopify["paid"] = [_row(12, 2, 1, 1, utm_source="facebook", utm_content=post_id)]

    review = await weekly.weekly_review(se_db)
    assert "Visits rose: 80 against 40, more than ordinary ups and downs." in review["text"]
    assert "Carts rose: 9 against 2" in review["text"]               # 7 apart, beyond 2·√11 ≈ 6.6
    assert "Checkouts rose" not in review["text"]                   # 4 against 1: too few to call
    assert [a["kind"] for a in review["actions"]] == ["ads"]
    assert review["actions"][0]["text"].startswith("Keep the budget on the ad for “Singing Bowl”")


@pytest.mark.asyncio
async def test_paid_results_per_shortlisted_video_reach_planning(se_db, shopify):
    post_id, _ = await post_store.create_post(se_db, {
        "content_type": "product_video", "product_ids": [], "title": "Singing Bowl", "angle": "The noisy flat",
        "dedupe_key": "k1"})
    shopify["paid"] = [_row(12, 2, 1, 1, utm_source="facebook", utm_content=post_id),
                       _row(14, 1, utm_source="facebook", utm_content="Facebook_UA")]
    await sr.collect_store_results(se_db)
    snapshot = await sr.store_results(se_db)
    assert [ad["post_id"] for ad in snapshot["ads"]] == [post_id]
    assert snapshot["ads_untagged"]["visits"] == 14
    assert sr.ads_for_planning(snapshot) == [{"angle": "The noisy flat", "content_type": "product_video",
                                              "ad_visits": 12, "added_to_cart": 2, "sold": 1}]
    snapshot["generated_at"] = int(time.time()) - sr.MAX_AGE_SECONDS - 60
    assert sr.ads_for_planning(snapshot) == []
