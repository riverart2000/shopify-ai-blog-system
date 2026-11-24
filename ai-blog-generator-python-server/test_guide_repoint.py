"""Pointing a guide article at the closest product still on sale."""
from __future__ import annotations

import pytest

from services import guide_repoint as gr

OLD = "w-king-speaker"
NEW_URL = "https://bioluxelab.com/products/bluetooth-sleep-headband"
BODY = (
    "<h2>Sound</h2><p>Some text about <a href=\"https://bioluxelab.com/blogs/guides/other\">another guide</a>.</p>\n"
    f"<p><a href=\"https://bioluxelab.com/products/{OLD}\" target=\"_blank\" rel=\"noopener\">Shop W-KING D9-1 Speaker</a></p>\n"
    "<div><ul>"
    f"<li><a href=\"https://shop.myshopify.com/products/{OLD}?variant=1\" style=\"color:#1d4ed8;\">W-KING D9-1 Speaker</a> (product)</li>"
    "<li><a href=\"https://shop.myshopify.com/products/massage-gun\">Massage Gun</a></li>"
    "</ul></div>"
)


def test_links_to_the_removed_product_go_to_the_replacement_and_say_so():
    body, changed = gr.repoint_html(BODY, old_handles={OLD}, new_url=NEW_URL, new_title="Sleep Headband & Speakers")
    assert changed == 2 and OLD not in body
    assert f'<a href="{NEW_URL}" target="_blank" rel="noopener">Shop Sleep Headband &amp; Speakers</a>' in body
    assert f'<a href="{NEW_URL}" style="color:#1d4ed8;">Sleep Headband &amp; Speakers</a> (product)' in body
    # Other links are untouched.
    assert "products/massage-gun\">Massage Gun</a>" in body and "blogs/guides/other\">another guide</a>" in body
    # One plain sentence, directly before the paragraph that holds the Shop link.
    note = '<p data-guide-repoint="true"><em>The exact product this article describes is no longer listed. '
    assert body.count(note) == 1
    assert body.index(note) < body.index("Shop Sleep Headband") and "</em></p>\n<p><a href" in body
    assert body.startswith("<h2>Sound</h2><p>Some text")


def test_a_guide_with_no_close_product_goes_to_a_collection_page():
    url = "https://bioluxelab.com/collections/home-fitness"
    body, changed = gr.repoint_html(BODY, old_handles={OLD}, new_url=url, new_title="Home Fitness", collection=True)
    assert changed == 2 and OLD not in body
    assert f'<a href="{url}" target="_blank" rel="noopener">Shop the Home Fitness collection</a>' in body
    assert f'<a href="{url}" style="color:#1d4ed8;">Home Fitness collection</a></li>' in body
    # It does not claim the collection is like the product.
    assert body.count("is no longer listed. You can browse our Home Fitness collection instead.</em></p>") == 1
    assert "closest" not in body
    again, _ = gr.repoint_html(body, old_handles={OLD}, new_url=url, new_title="Home Fitness", collection=True)
    assert again == body


def test_running_it_again_changes_nothing():
    once, _ = gr.repoint_html(BODY, old_handles={OLD}, new_url=NEW_URL, new_title="Sleep Headband")
    twice, changed = gr.repoint_html(once, old_handles={OLD}, new_url=NEW_URL, new_title="Sleep Headband")
    assert twice == once and changed == 0


def test_an_article_with_no_shop_link_gets_one():
    body, changed = gr.repoint_html("<p>Text only.</p>", old_handles={OLD}, new_url=NEW_URL, new_title="Sleep Headband")
    assert changed == 0 and body.endswith(f'<p><a href="{NEW_URL}" target="_blank" rel="noopener">Shop Sleep Headband</a></p>')
    assert body.count("no longer listed") == 1


@pytest.mark.asyncio
async def test_store_results_credit_the_replacement_product(se_db, monkeypatch):
    import shopify_client
    from db.social_engine import products as product_store
    from db.social_engine.connection import connect
    from services.social_engine.analytics import store_results as sr

    await product_store.upsert_product(se_db, {
        "product_id": "7", "title": "Sleep Headband", "handle": "bluetooth-sleep-headband", "available": True,
        "status": "ACTIVE", "price_min": 20, "price_max": 20, "url": NEW_URL,
        "published_at": "2026-01-01T00:00:00Z", "shopify_created_at": "2026-01-01T00:00:00Z"})
    async with connect() as conn:
        await conn.execute(
            "INSERT INTO generations (store_id, store_name, blog_handle, prompt_id, prompt_text, title, summary, "
            "article_url, status) VALUES (?,?,?,?,?,?,?,?, 'published')",
            (se_db, "B", "guides", "p", f"Product URL: https://bioluxelab.com/products/{OLD}", "t", "",
             "https://bioluxelab.com/blogs/guides/speaker-review"))
        await conn.commit()

    async def fake(store, query):
        if "landing_page_path" in query:
            return [{"landing_page_path": "/blogs/guides/speaker-review", "sessions": "30",
                     "sessions_with_cart_additions": "12", "sessions_that_reached_checkout": "6",
                     "sessions_that_completed_checkout": "0"}]
        return []

    monkeypatch.setattr(shopify_client, "run_shopifyql_query", fake)
    await sr.collect_store_results(se_db)
    assert (await sr.store_results(se_db))["guides"][0]["on_sale"] is False

    assert await gr.remember(se_db, {"/blogs/guides/Speaker-Review": "bluetooth-sleep-headband"}) == {
        "/blogs/guides/speaker-review": "bluetooth-sleep-headband"}
    await sr.collect_store_results(se_db)
    snapshot = await sr.store_results(se_db)
    assert snapshot["guides"][0]["on_sale"] is True and snapshot["guides"][0]["products"] == ["Sleep Headband"]
    assert snapshot["products"][0]["product_id"] == "7" and snapshot["products"][0]["carts"] == 12


@pytest.mark.asyncio
async def test_an_unpublished_guide_is_forgotten(se_db):
    await gr.remember("store_1", {"/blogs/guides/A": "headband", "/blogs/guides/b": "mat"})
    await gr.forget("store_1", ["/blogs/guides/a"])
    assert await gr.repoints("store_1") == {"/blogs/guides/b": "mat"}
