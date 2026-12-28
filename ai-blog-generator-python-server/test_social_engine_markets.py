"""Promotions for the UK, the US or both: posting hours, prices and caption language per market."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from services.social_engine.campaigns.base import ScheduleConfig
from services.social_engine.campaigns.rules.promotion import PromotionConfig
from services.social_engine.context import StoreContext
from services.social_engine.markets import apply_market, market_for, post_market_for, schedule_for
from services.social_engine.scheduling.slots import SlotPlanner
from services.social_engine.settings import EngineSettings, ScheduleSettings

NY = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")


def sctx() -> StoreContext:
    return StoreContext(store_id="store_1", store={}, store_config=None, settings=EngineSettings())


PRODUCTS = [
    {"product_id": "111", "gid": "gid://shopify/Product/111", "title": "Foam Roller", "price_min": 26.19,
     "price_max": 26.19, "compare_at_max": None, "on_sale": False},
    {"product_id": "222", "title": "Loop Bands", "price_min": 13.47, "price_max": 13.47, "compare_at_max": None},
]


async def fake_shopify(store, query, variables):
    assert variables["ids"] == ["gid://shopify/Product/111", "gid://shopify/Product/222"]
    return {"nodes": [{"id": "gid://shopify/Product/111", "contextualPricing": {
        "minVariantPricing": {"price": {"amount": "36.0", "currencyCode": "USD"}, "compareAtPrice": {"amount": "0.0"}},
        "maxVariantPricing": {"price": {"amount": "36.0", "currencyCode": "USD"}, "compareAtPrice": {"amount": "0.0"}},
    }}]}  # no US price for the second product


def test_markets_from_countries():
    assert market_for(("US",)) == "US" and market_for(["GB"]) == "GB" and market_for(("GB", "US")) == "both"
    assert PromotionConfig(start_date=date(2026, 11, 1)).market == "GB"  # existing promotions behave as before


@pytest.mark.asyncio
async def test_us_posts_show_shopifys_dollar_prices_and_american_english():
    ctx, shown, texts, warnings = await apply_market(sctx(), PRODUCTS, {"promo_text": "Sale"}, "US",
                                                     graphql=fake_shopify)
    assert shown[0]["price_min"] == 36.0 and shown[0]["currency"] == "USD"
    assert shown[1]["price_min"] is None  # no US price: none shown rather than a £ one
    assert PRODUCTS[0]["price_min"] == 26.19  # the post's snapshot keeps the store's own prices
    assert ctx.settings.brand.currency_symbol == "$" and ctx.settings.captions.language == "en-US"
    assert "United States" in texts["audience"] and texts["promo_text"] == "Sale" and not warnings


@pytest.mark.asyncio
async def test_us_price_ignores_sold_out_options():
    async def shopify(_store, _query, variables):
        assert variables["ids"] == ["gid://shopify/ProductVariant/2"]
        return {"nodes": [{"id": "gid://shopify/ProductVariant/2", "contextualPricing": {
            "price": {"amount": "40.0", "currencyCode": "USD"}, "compareAtPrice": {"amount": "50.0"}}}]}

    product = {**PRODUCTS[0], "variants": [{"gid": "gid://shopify/ProductVariant/1", "available": False},
                                           {"gid": "gid://shopify/ProductVariant/2", "available": True}]}
    _, shown, _, _ = await apply_market(sctx(), [product], {}, "US", graphql=shopify)
    assert (shown[0]["price_min"], shown[0]["price_max"], shown[0]["compare_at_max"]) == (40.0, 40.0, 50.0)


@pytest.mark.asyncio
async def test_us_posts_without_any_us_price_show_no_prices():
    async def broken(store, query, variables):
        raise RuntimeError("Shopify is down")

    ctx, shown, _, warnings = await apply_market(sctx(), PRODUCTS, {}, "US", graphql=broken)
    assert not ctx.settings.brand.show_price and not ctx.settings.captions.include_price
    assert all(p["price_min"] is None for p in shown) and warnings


@pytest.mark.asyncio
async def test_both_countries_show_no_prices_and_uk_is_unchanged():
    ctx, shown, texts, _ = await apply_market(sctx(), PRODUCTS, {}, "both")
    assert not ctx.settings.brand.show_price and not ctx.settings.captions.include_price and shown == PRODUCTS
    assert "UK and the US" in texts["audience"]
    original = sctx()
    same, shown, texts, _ = await apply_market(original, PRODUCTS, {"a": "b"}, "GB")
    assert same is original and texts == {"a": "b"}


def test_us_promotions_post_in_new_york_daytime():
    schedule = schedule_for("US", ScheduleConfig())
    assert schedule.timezone == "America/New_York" and (schedule.window_start, schedule.window_end) == ("09:00", "21:00")
    assert schedule_for("GB", ScheduleConfig()) == ScheduleConfig()
    planner = SlotPlanner(ScheduleSettings(use_best_times=False, posts_per_channel_per_day=4),
                          [{"channel_id": "fb", "provider": "facebook"}], [],
                          now=datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc))
    for _ in range(3):
        when = planner.next_slot(["fb"], day=date(2026, 11, 26), window=schedule.window())
        assert when is not None
        local = when.astimezone(NY)
        assert local.date() == date(2026, 11, 26) and 9 <= local.hour < 21
        planner.reserve(["fb"], when)
    both = schedule_for("both", ScheduleConfig())
    planner = SlotPlanner(ScheduleSettings(use_best_times=False), [{"channel_id": "fb", "provider": "facebook"}], [],
                          now=datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc))
    when = planner.next_slot(["fb"], day=date(2026, 11, 27), window=both.window())
    assert 12 <= when.astimezone(LONDON).hour < 22


def test_a_promotion_can_set_its_own_hours_and_zone():
    with pytest.raises(ValueError):
        ScheduleConfig(timezone="Mars/Olympus")
    own = schedule_for("US", ScheduleConfig(window_start="07:00"))
    assert own.window_start == "07:00" and own.window_end == "21:00"


def test_post_market_for_products():
    p = lambda m: {"markets": m}
    assert post_market_for([p(["US"])]) == "US"
    assert post_market_for([p(["GB"])]) == "GB"
    assert post_market_for([p(["GB", "US"])]) == "both"
    assert post_market_for([p(["GB", "US", "DE"])]) == "both"
    assert post_market_for([p(None)]) == "GB"
    assert post_market_for([p(["US"]), p(["GB", "US"])]) == "US"
    assert post_market_for([p(["US"]), p(None)]) == "US"
    assert post_market_for([p(["US"]), p(["GB"])]) is None
    assert post_market_for([]) == "GB"


@pytest.mark.asyncio
async def test_pick_products_never_mixes_markets():
    import random
    from types import SimpleNamespace
    from services.social_engine.campaigns.selection import pick_products

    rctx = SimpleNamespace(sctx=sctx(), rng=random.Random(1), now=datetime(2026, 12, 10, tzinfo=timezone.utc))
    candidates = [
        {"product_id": "1", "markets": ["US"], "shopify_created_at": "2026-12-09T00:00:00Z"},
        {"product_id": "2", "markets": ["GB"], "shopify_created_at": "2026-12-08T00:00:00Z"},
        {"product_id": "3", "markets": ["GB", "US"], "shopify_created_at": "2026-12-07T00:00:00Z"},
        {"product_id": "4", "markets": None, "shopify_created_at": "2026-12-06T00:00:00Z"},
    ]
    picked = await pick_products(rctx, count=3, order="latest", candidates=candidates)
    assert [p["product_id"] for p in picked] == ["1", "3", "4"]
    assert post_market_for(picked) == "US"


def _rule_ctx(schedule: ScheduleConfig | None = None):
    import random
    from services.social_engine.campaigns.base import ProductFilter, RuleContext

    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    planner = SlotPlanner(ScheduleSettings(use_best_times=False, posts_per_channel_per_day=4),
                          [{"channel_id": "fb", "provider": "facebook"}], [], now=now)
    return RuleContext(sctx=sctx(), campaign={"id": "c1", "name": "Everyday"}, config=ScheduleConfig(),
                       product_filter=ProductFilter(), schedule=schedule or ScheduleConfig(),
                       channels=[{"channel_id": "fb", "provider": "facebook"}], planner=planner, now=now,
                       rng=random.Random(3), state={})


def _product(markets):
    return {"product_id": "111", "title": "Foam Roller", "markets": markets}


@pytest.mark.asyncio
async def test_us_only_product_gets_us_market_and_new_york_hours():
    from services.social_engine.campaigns.rules._common import make_item
    from services.social_engine.markets import MARKETS

    rctx = _rule_ctx()
    item = make_item(rctx, dedupe_key="k", content_type="product_video", products=[_product(["US"])])
    assert item.market == "US" and item.options["market"] == "US"
    assert rctx.schedule_item(item, day=date(2026, 12, 11))
    us = MARKETS["US"]
    for when in item.channel_times.values():
        local = datetime.fromtimestamp(when, NY)
        assert us.window_start <= local.strftime("%H:%M") < us.window_end
    ctx, shown, _, _ = await apply_market(sctx(), [{**PRODUCTS[0], "markets": ["US"]}], {}, item.options["market"],
                                          graphql=fake_shopify_one)
    assert ctx.settings.brand.currency_symbol == "$" and shown[0]["price_min"] == 16.0


async def fake_shopify_one(store, query, variables):
    price = {"price": {"amount": "16.0", "currencyCode": "USD"}, "compareAtPrice": None}
    return {"nodes": [{"id": "gid://shopify/Product/111",
                       "contextualPricing": {"minVariantPricing": price, "maxVariantPricing": price}}]}


@pytest.mark.asyncio
async def test_both_market_product_gets_both_hours_and_no_price():
    from services.social_engine.campaigns.rules._common import make_item

    rctx = _rule_ctx()
    item = make_item(rctx, dedupe_key="k", content_type="product_video", products=[_product(["GB", "US"])])
    assert item.market == "both" and item.options["market"] == "both"
    assert rctx.schedule_item(item, day=date(2026, 12, 11))
    assert all(12 <= datetime.fromtimestamp(t, LONDON).hour < 22 for t in item.channel_times.values())
    ctx, _, _, _ = await apply_market(sctx(), PRODUCTS, {}, item.options["market"])
    assert ctx.settings.captions.include_price is False


def test_unknown_market_product_behaves_as_before():
    from services.social_engine.campaigns.rules._common import make_item

    rctx = _rule_ctx()
    item = make_item(rctx, dedupe_key="k", content_type="product_video", products=[_product(None)])
    assert item.market == "GB" and "market" not in item.options   # no ship line until the country is known
    assert schedule_for(item.market, rctx.schedule) == rctx.schedule   # the store's own window


def test_planned_post_keeps_its_market_when_product_changes():
    from services.social_engine.campaigns.rules._common import make_item

    product = _product(["GB", "US"])
    item = make_item(_rule_ctx(), dedupe_key="k", content_type="product_video", products=[product])
    product["markets"] = ["US"]
    assert item.options["market"] == "both"


def test_make_item_never_mixes_markets():
    from services.social_engine.campaigns.rules._common import make_item

    item = make_item(_rule_ctx(), dedupe_key="k", content_type="collage", products=[
        _product(["US"]), {**_product(["GB"]), "product_id": "222"}, {**_product(["GB", "US"]), "product_id": "333"},
        {**_product([]), "product_id": "444"}])
    assert item.product_ids == ["111", "333"] and item.market == "US"


def test_a_promotions_own_market_wins():
    from services.social_engine.campaigns.rules._common import make_item

    item = make_item(_rule_ctx(), dedupe_key="k", content_type="single_product",
                     products=[_product(["GB", "US"])], options={"market": "GB"})
    assert item.market == "GB" and item.options["market"] == "GB"


def test_posts_without_products_have_no_market():
    from services.social_engine.campaigns.rules._common import make_item

    item = make_item(_rule_ctx(), dedupe_key="k", content_type="quote", products=[])
    assert "market" not in item.options and item.market == "GB"
