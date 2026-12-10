"""Store results: what Shopify says each product and post brought, and how that steers product selection."""
from __future__ import annotations

import time

import pytest

import shopify_client
from db.social_engine import observability
from db.social_engine import posts as post_store
from db.social_engine import products as product_store
from db.social_engine.connection import connect
from services.social_engine.ai.decisions import pre_rank_candidates
from services.social_engine.analytics import store_results as sr
from services.social_engine.campaigns.selection import candidate_summary


def _row(sessions, carts=0, checkouts=0, bought=0, **dims):
    return {**dims, "sessions": str(sessions), "sessions_with_cart_additions": str(carts),
            "sessions_that_reached_checkout": str(checkouts), "sessions_that_completed_checkout": str(bought)}


async def _product(store_id: str, pid: str, handle: str, title: str) -> None:
    await product_store.upsert_product(store_id, {
        "product_id": pid, "title": title, "handle": handle, "url": f"https://bioluxelab.com/products/{handle}",
        "price_min": 20, "price_max": 20, "available": True, "status": "ACTIVE",
        "published_at": "2026-01-01T00:00:00Z", "shopify_created_at": "2026-01-01T00:00:00Z",
    })


async def _guide(store_id: str, slug: str, product_handle: str) -> None:
    async with connect() as conn:
        await conn.execute(
            "INSERT INTO generations (store_id, store_name, blog_handle, prompt_id, prompt_text, title, summary, "
            "article_url, status) VALUES (?,?,?,?,?,?,?,?, 'published')",
            (store_id, "BioluxeLab", "guides", "p", f"Write about it.\nProduct URL: https://bioluxelab.com/products/{product_handle}",
             slug, "", f"https://bioluxelab.com/blogs/guides/{slug}"),
        )
        await conn.commit()


@pytest.fixture
def shopify(monkeypatch):
    """Answers ShopifyQL from canned rows and records every query."""
    state = {"queries": [], "landing": [], "tracked": [], "sales": [], "totals": [_row(100, 9, 4, 1)], "fail": ""}

    async def fake(store, query):
        state["queries"].append(query)
        if state["fail"] and state["fail"] in query:
            raise shopify_client.ShopifyError("no access")
        if "FROM sales" in query:
            return state["sales"]
        if "utm_content" in query:
            return state["tracked"]
        if "landing_page_path" in query:
            return state["landing"]
        return state["totals"]

    monkeypatch.setattr(shopify_client, "run_shopifyql_query", fake)
    return state


@pytest.mark.asyncio
async def test_collects_visits_carts_and_sales_per_product_and_per_post(se_db, shopify):
    await _product(se_db, "1", "mask", "Gel Mask")
    await _product(se_db, "2", "bowl", "Singing Bowl")
    await _product(se_db, "3", "mat", "Yoga Mat")
    await _guide(se_db, "bowl-ritual", "bowl")
    await _guide(se_db, "speaker-review", "speaker")       # the speaker is no longer in the catalogue
    post_id, _ = await post_store.create_post(se_db, {
        "content_type": "product_video", "product_ids": ["3"], "title": "Yoga Mat", "dedupe_key": "k1"})
    shopify["landing"] = [
        _row(20, 1, 1, landing_page_path="/products/mask"),
        _row(5, 1, 1, landing_page_path="/en-gb/products/bowl?variant=9"),
        _row(4, 2, 0, landing_page_path="/blogs/guides/bowl-ritual"),
        _row(30, 12, 6, landing_page_path="/blogs/guides/speaker-review"),
        _row(50, 3, 2, landing_page_path="/"),
        _row(6, 2, 1, landing_page_path="/products/mat"),
        _row(2, landing_page_path="/products/unknown-product"),
    ]
    shopify["tracked"] = [
        _row(6, 2, 1, utm_source="Facebook", utm_content=post_id),
        _row(9, utm_source="ig", utm_content="link_in_bio"),           # not a post: ignored
        _row(28, utm_source="facebook", utm_content="52537233263858"),  # shop feed: ignored
    ]
    shopify["sales"] = [{"product_id": "2", "orders": "1", "net_items_sold": "2"}]

    summary = await sr.collect_store_results(se_db)
    assert summary["from_posts"] == {"visits": 6, "carts": 2, "checkouts": 1, "purchases": 0}
    assert all("human_or_bot_session = 'human'" in q for q in shopify["queries"] if "FROM sessions" in q)

    snapshot = await sr.store_results(se_db)
    products = {p["product_id"]: p for p in snapshot["products"]}
    # The bowl: product page + its guide article + one order.
    assert (products["2"]["visits"], products["2"]["carts"], products["2"]["guide_visits"], products["2"]["orders"]) == (9, 3, 4, 1)
    assert products["1"]["carts"] == 1 and products["1"]["visits"] == 20
    assert products["3"]["post_visits"] == 6 and products["3"]["visits"] == 6
    assert snapshot["products"][0]["product_id"] == "2" and snapshot["products"][0]["score"] == 1.0
    assert 0 < products["1"]["score"] < 1
    # The busiest guide is for a product that was removed: reported, credited to nobody.
    speaker = snapshot["guides"][0]
    assert speaker["path"] == "/blogs/guides/speaker-review" and speaker["on_sale"] is False and speaker["carts"] == 12
    assert snapshot["posts"] == [{"post_id": post_id, "title": "Yoga Mat", "content_type": "product_video",
                                  "network": "facebook", "visits": 6, "carts": 2, "checkouts": 1, "purchases": 0}]
    assert snapshot["by_network"][0]["network"] == "facebook"

    scores = await sr.store_scores(se_db)
    assert set(scores) >= {"1", "2"} and scores["2"]["score"] == 1.0
    facts = sr.summary_for_planning(scores)
    assert facts[0] == {"id": "2", "store_visits": 9, "added_to_cart": 3, "reached_checkout": 1, "sold": 1}


@pytest.mark.asyncio
async def test_missing_sales_or_tracking_data_does_not_lose_the_product_figures(se_db, shopify):
    await _product(se_db, "1", "mask", "Gel Mask")
    shopify["landing"] = [_row(8, 2, 1, landing_page_path="/products/mask")]
    shopify["fail"] = "FROM sales"
    await sr.collect_store_results(se_db)
    assert (await sr.store_scores(se_db))["1"]["carts"] == 2


@pytest.mark.asyncio
async def test_old_snapshot_no_longer_steers_selection(se_db, shopify):
    await _product(se_db, "1", "mask", "Gel Mask")
    shopify["landing"] = [_row(8, 2, 1, landing_page_path="/products/mask")]
    await sr.collect_store_results(se_db)
    snapshot = await sr.store_results(se_db)
    snapshot["generated_at"] = int(time.time()) - sr.MAX_AGE_SECONDS - 60
    await observability.set_state(f"store_results:{se_db}", snapshot)
    assert await sr.store_scores(se_db) == {}
    assert await sr.store_results(se_db)          # still shown on the Analytics page


@pytest.mark.asyncio
async def test_a_product_people_added_to_cart_is_ranked_above_one_that_was_only_liked(se_db, shopify):
    from services.social_engine.campaigns.rules import _common

    for pid, handle in (("1", "mask"), ("2", "bowl"), ("3", "mat")):
        await _product(se_db, pid, handle, handle.title())
    shopify["landing"] = [_row(10, 3, 2, landing_page_path="/products/bowl"), _row(3, landing_page_path="/products/mat")]
    await sr.collect_store_results(se_db)

    class Rule:           # the two fields performance_scores reads
        store_id = se_db

    scores = await _common.performance_scores(Rule())      # type: ignore[arg-type]
    assert scores["2"] == 1.0 and 0 < scores["3"] < 0.2 and "1" not in scores

    now = time.time()
    products = [{"product_id": pid, "title": f"P{pid}", "last_posted_at": now - 20 * 86400, "post_count": 2,
                 "shopify_created_at": "2026-01-01T00:00:00Z"} for pid in ("1", "2", "3")]
    ranked = pre_rank_candidates([candidate_summary(p, now=now, performance_score=scores.get(p["product_id"], 0.0))
                                  for p in products])
    assert [c["product_id"] for c in ranked] == ["2", "3", "1"]


def test_paths_and_points():
    assert sr.product_handle("/en-gb/products/My-Mask?variant=1") == "my-mask"
    assert sr.product_handle("/collections/all") == ""
    assert sr.article_path("https://bioluxelab.com/blogs/guides/a-post?utm=1") == "/blogs/guides/a-post"
    assert sr.article_path("/fr/blogs/guides/a-post") == "/blogs/guides/a-post"
    assert sr.article_path("/blogs/guides") == ""
    # A sale outweighs any number of visits; visits are capped.
    assert sr.points({"visits": 500}) == sr.points({"visits": 15}) < sr.points({"carts": 1, "visits": 1})
    assert sr.points({"purchases": 1, "carts": 1, "checkouts": 1}) > sr.points({"carts": 2, "checkouts": 1, "visits": 15})
    assert sr.points({"purchases": 1, "orders": 1}) == sr.points({"orders": 1})   # one sale is not counted twice


async def _video(store_id: str, key: str, views: dict[str, int], *, content_type="product_video", link=True,
                 product="", rule_type="smartq", product_ids=()) -> str:
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": content_type, "title": key, "dedupe_key": key, "base_caption": f"<p>About {key}</p>",
        "rule_type": rule_type, "product_ids": list(product_ids),
        "link_url": f"https://bioluxelab.com/products/{product or key}?utm_medium=autopilot" if link else ""})
    await post_store.add_asset(store_id, {"post_id": post_id, "kind": "video", "format": "story", "path": f"{key}.mp4"})
    await post_store.replace_targets(store_id, post_id, [
        {"channel_id": f"ch_{provider}", "provider": provider} for provider in views])
    for target in await post_store.list_targets_for_post(post_id):
        await post_store.update_target(target["id"], status="published", published_at=int(time.time()) - 3600,
                                       release_url=f"https://{target['provider']}.example/{key}")
        await post_store.add_post_metrics(store_id, target, {"views": views[target["provider"]]}, period_days=7, raw=[])
    return post_id


@pytest.mark.asyncio
async def test_ad_candidates_are_the_most_watched_videos_with_a_paid_link(se_db):
    from services.social_engine.analytics.reports import ad_candidates

    for pid in ("7", "8"):
        await product_store.upsert_product(se_db, {"product_id": pid, "title": f"P{pid}", "handle": f"p{pid}",
                                                   "url": f"https://bioluxelab.com/products/p{pid}", "status": "ACTIVE"})
    await product_store.set_product_markets(se_db, {"7": ["US"]})   # 8 not looked up yet
    quiet = await _video(se_db, "bowl", {"facebook": 3}, product_ids=["8"])
    winner = await _video(se_db, "mat", {"facebook": 40, "youtube": 200}, product_ids=["7"])
    await _video(se_db, "unwatched", {"facebook": 0})
    await _video(se_db, "founder", {"facebook": 900}, link=False)             # nothing to send people to
    await _video(se_db, "picture", {"facebook": 900}, content_type="collage")  # not a video
    await _video(se_db, "mat again", {"facebook": 100}, product="mat")         # the mat already has a better one
    await _video(se_db, "sale", {"facebook": 900}, rule_type="promotion")      # its code will have run out

    result = await ad_candidates(se_db)
    assert [c["post_id"] for c in result["candidates"]] == [winner, quiet] and result["size"] == 3
    best = result["candidates"][0]
    assert best["watched"] == 240 and best["text"] == "About mat" and best["video_asset_id"]
    assert best["post_url"] == "https://facebook.example/mat"
    assert best["sold_in"] == "US only" and result["candidates"][1]["sold_in"] == ""
    assert best["link"] == ("https://bioluxelab.com/products/mat?utm_source=facebook&utm_medium=paid"
                            f"&utm_campaign=autopilot-winners&utm_content={winner}")
