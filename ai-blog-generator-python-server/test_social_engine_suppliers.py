"""Supplier stock from DSers: the login, the check, the page's comparison and the two stock buttons.

DSers is an in-memory fake MCP server; nothing here touches the network.
"""
from __future__ import annotations

import json
import stat
import time
from urllib.parse import parse_qs

import httpx
import pytest

from db.social_engine import products as product_store
from db.social_engine import supplier_stock
from services.social_engine import http as se_http
from services.social_engine.catalog import dsers, supplier_cost, supplier_links, suppliers
from services.social_engine.errors import ConfigurationError, ExternalServiceError, NotFoundError, RateLimited, ValidationError


def _variant(vid, title, stock):
    return {"id": vid, "title": title, "inventory_quantity": stock, "available": stock > 0}


class FakeDsers:
    def __init__(self):
        self.token, self.refreshes, self.updates, self.calls = "good", 0, [], []
        self.shop = "bioluxe-test"
        self.shipped_to = []
        self.quote = {}
        self.updated = None      # override the acknowledged count
        self.broken: set[str] = set()
        # dsers id → (variant ids, {variant: supplier quantity}, supplier listing)
        self.products = {"d1": (["11", "12"], {"11": 82, "12": 46}, "s1"),
                         "d2": (["21"], {}, "s2"), "d3": (["31"], {}, "s3")}
        self.listings = {"s2": "OffLine", "s3": "OnSelling"}
        self.mappings: dict[str, dict] = {}     # dsers id → get_store_product_mapping answer
        self.details: dict[str, dict] = {}      # supplier listing → its options and variants
        self.links: list[dict] = []             # apply_product_mapping calls
        self.keeps_links = True
        self.error = "try later"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            form = parse_qs(request.content.decode())
            if form["refresh_token"] != ["r1"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": self.token, "refresh_token": "r2", "expires_in": 3600})
        if request.headers["authorization"] != f"Bearer {self.token}":
            return httpx.Response(401, json={"error": "invalid_token"})
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"id": body["id"], "result": {"protocolVersion": "2025-06-18"}},
                                  headers={"mcp-session-id": "sess"})
        assert request.headers["mcp-session-id"] == "sess"
        if "id" not in body:
            return httpx.Response(202)
        tool, args = body["params"]["name"], body["params"]["arguments"]
        self.calls.append(tool)
        if args.get("dsers_product_id") in self.broken:
            result = {"isError": True, "content": [{"type": "text", "text": self.error}]}
        else:
            result = {"content": [{"type": "text", "text": json.dumps(getattr(self, tool)(args))}]}
        event = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': result})}\n\n"
        return httpx.Response(200, text=event, headers={"content-type": "text/event-stream"})

    def list_stores(self, args):
        return {"stores": [{"dsers_store_id": "9", "sales_store_id": self.shop}]}

    def list_managed_store_products(self, args):
        ids = list(self.products)
        page = ids[2:] if args.get("cursor") else ids[:2]
        return {"items": [{"dsers_product_id": i, "mapped_supplier_product_list": [
            {"supplier_platform_id": "ali", "supplier_product_id": self.products[i][2]}]} for i in page],
            "pagination": {"has_more": not args.get("cursor"), "next_cursor": "" if args.get("cursor") else "p2"}}

    def get_managed_store_product(self, args):
        variants, stock, _ = self.products[args["dsers_product_id"]]
        return {"product_mapping_type": "MapBas", "sales_product_ship_to_country_code": "UK",
                "primary_supplier_product_variant_mapping_list": [
                    {"sales_product_variant_id": v, "supplier_product_variant_id": f"o{v}",
                     "supplier_product_variant_inventory_quantity": q} for v, q in stock.items()],
                "sales_product_variant_list": [{"sales_product_variant_id": v} for v in variants],
                "sales_product_variant_effective_supplier_inventory_list": [
                    {"sales_product_variant_id": v, "sales_product_variant_effective_supplier_inventory_quantity": q}
                    for v, q in stock.items()]}

    def get_store_product_mapping(self, args):
        return self.mappings.get(args["dsers_product_id"], {"mapping_type": "Advanced", "mapping": []})

    def apply_product_mapping(self, args):
        self.links.append(args)
        pairs = {(p["sales_option_id"], p["sales_option_value_id"]) for m in args["basic_option_maps"] for p in m["option_pairs"]}
        for change in args["mapping"]:   # DSers refuses a link without a pair for each of our options
            row = next(r for r in self.mappings[args["dsers_product_id"]]["mapping"]
                       if r["sales_product_variant_id"] == change["sales_product_variant_id"])
            assert not change["mappings"] or {(o["option_id"], o["option_value_id"])
                                              for o in row["sales_product_variant_options"]} <= pairs
        if self.keeps_links:
            stock = self.products[args["dsers_product_id"]][1]
            for change in args["mapping"]:
                row = next(r for r in self.mappings[args["dsers_product_id"]]["mapping"]
                           if r["sales_product_variant_id"] == change["sales_product_variant_id"])
                row["mappings"] = change["mappings"]
                if change["mappings"]:
                    stock[change["sales_product_variant_id"]] = 6
        return {}

    def search_ai_mapping_candidates(self, args):
        self.shipped_to.append(args["ship_to"])
        quote = {"amount": "1.41", "currency": "USD", "min_days": 2, "max_days": 7, "ship_from": "UK", **self.quote}
        base = {"supplier_platform_id": "ali", "supplier_platform_name": "AliExpress", "supplier_product_title": "Wrap",
                "supplier_product_min_price_amount": "15", "supplier_product_max_price_amount": "35",
                "supplier_product_currency": "USD"}
        return {"candidates": [
            {**base, "supplier_product_id": "s9", "supplier_product_inventory_quantity": 40,
             "supplier_product_freight_quotes": [{**quote, "amount": "28.57"}, quote]},
            {**base, "supplier_product_id": "s8", "supplier_product_inventory_quantity": 40,
             "supplier_product_freight_quotes": []}]}   # doesn't deliver here

    def batch_get_supplier_products(self, args):
        return {"items": [{"request_id": i["request_id"], "status": "success", "detail": {
            "supplier_product_listing_status": self.listings.get(i["supplier_product_id"], "OnSelling"),
            **self.details.get(i["supplier_product_id"], {})}} for i in args["items"]]}

    def update_managed_store_product(self, args):
        assert args["stock_auto_sync_action"] == "keep"
        self.updates.append({u["sales_product_variant_id"]: u["sales_product_variant_inventory_quantity"]
                             for u in args["stock_updates"]})
        return {"stock_variants_updated": len(args["stock_updates"]) if self.updated is None else self.updated}


def _auth(**changes):
    dsers._write_auth({"base_url": "https://dsers.test", "client_id": "c", "access_token": "good",
                       "refresh_token": "r1", "expires_at": int(time.time()) + 3600, **changes})


@pytest.fixture
async def fake(se_db):
    for pid, title, variants in (("1", "Headband", [_variant("11", "Grey", 975), _variant("12", "Black", 0)]),
                                 ("2", "Ankle wrap", [_variant("21", "1pc", 5)]),
                                 ("3", "Massager", [_variant("31", "Default Title", 0)])):
        await product_store.upsert_product(se_db, {"product_id": pid, "title": title, "handle": title,
                                                   "available": True, "variants": variants})
    server = FakeDsers()
    se_http.TRANSPORT_OVERRIDES["dsers"] = httpx.MockTransport(server.handler)
    _auth()
    return server


pytestmark = pytest.mark.anyio


async def test_check_compares_every_option_and_explains_missing_suppliers(fake, se_db):
    assert await suppliers.sync_supplier_stock(se_db) == {"checked": 3, "failed": 0, "problems": 2, "relinked": 0}
    views = await suppliers.supplier_views(se_db)
    assert views["1"]["state"] == "could_sell" and views["1"]["can_match"]
    assert [(o["title"], o["shop"], o["supplier"], o["state"]) for o in views["1"]["options"]] == [
        ("Black", 0, 46, "could_sell"), ("Grey", 975, 82, "shop_too_high")]
    assert (views["2"]["state"], views["2"]["listing"]) == ("selling_unavailable", "gone")
    assert not views["2"]["can_match"] and views["2"]["can_zero"]
    assert not views["1"]["can_zero"]   # its supplier has stock: nothing to take off sale
    assert (views["3"]["state"], views["3"]["listing"]) == ("unavailable", "relink")
    assert fake.updates == [{"21": 0}]   # only the product whose supplier is gone


async def test_one_unreadable_product_keeps_its_last_numbers(fake, se_db):
    await suppliers.sync_supplier_stock(se_db)
    fake.broken = {"d1"}
    assert (await suppliers.sync_supplier_stock(se_db))["failed"] == 1
    assert (await supplier_stock.list_stock(se_db))["1"]["quantities"] == {"11": 82, "12": 46}
    fake.broken = {"d1", "d2", "d3"}
    for product in ("2", "3"):
        await supplier_stock.set_broken_state(se_db, product, "")   # due another look
    with pytest.raises(ExternalServiceError):
        await suppliers.sync_supplier_stock(se_db)


async def test_products_no_longer_in_dsers_are_forgotten(fake, se_db):
    await suppliers.sync_supplier_stock(se_db)
    del fake.products["d3"]
    await suppliers.sync_supplier_stock(se_db)
    assert set(await supplier_stock.list_stock(se_db)) == {"1", "2"}


async def test_match_uses_fresh_numbers_and_zeroes_options_without_a_supplier(fake, se_db):
    await suppliers.sync_supplier_stock(se_db)
    fake.updates.clear()
    fake.products["d1"] = (["11", "12"], {"11": 80}, "s1")
    assert await suppliers.set_shop_stock(se_db, "1", "match") == {"options": 2, "total": 80}
    assert fake.updates == [{"11": 80, "12": 0}]


async def test_zero_and_refusals(fake, se_db):
    await suppliers.sync_supplier_stock(se_db)
    fake.updates.clear()
    with pytest.raises(ValidationError):
        await suppliers.set_shop_stock(se_db, "2", "match")   # no numbers: never guess
    assert not fake.updates
    await suppliers.set_shop_stock(se_db, "2", "zero")
    assert fake.updates == [{"21": 0}]
    fake.updated = 0
    with pytest.raises(ExternalServiceError):   # DSers accepted the call but changed nothing
        await suppliers.set_shop_stock(se_db, "2", "zero")


async def test_expired_or_refused_login_renews_itself_once(fake, se_db):
    _auth(expires_at=0, access_token="old")
    await suppliers.sync_supplier_stock(se_db)
    assert fake.refreshes == 1
    assert stat.S_IMODE(dsers.auth_path().stat().st_mode) == 0o600
    _auth(access_token="revoked")   # not expired, but DSers says 401
    await suppliers.sync_supplier_stock(se_db)
    assert fake.refreshes == 2
    _auth(access_token="revoked", refresh_token="dead")
    with pytest.raises(ConfigurationError):
        await suppliers.sync_supplier_stock(se_db)


async def test_skips_without_a_login_or_for_another_shop(fake, se_db):
    fake.shop = "someone-else"
    assert "skipped" in await suppliers.sync_supplier_stock(se_db)
    dsers.auth_path().unlink()
    assert "skipped" in await suppliers.sync_supplier_stock(se_db)


async def test_products_route_filters_and_sync_queues_the_check(fake, se_db, monkeypatch):
    from db.social_engine import jobs as job_store
    from routes.social_engine import content

    await suppliers.sync_supplier_stock(se_db)
    page = await content.products(store_id=se_db, supplier_problems=True)
    assert [row["title"] for row in page["products"]] == ["Ankle wrap", "Massager"]
    assert page["suppliers"]["connected"] and page["suppliers"]["problems"] == 2
    await content.products_sync(content.SyncRequest(store_id=se_db))   # just checked: not again
    assert {job["type"] for job in await job_store.list_jobs()} == {"catalog.sync"}
    monkeypatch.setattr(content, "SUPPLIER_CHECK_EVERY", -5)
    await content.products_sync(content.SyncRequest(store_id=se_db))
    assert {job["type"] for job in await job_store.list_jobs()} == {"catalog.sync", "catalog.suppliers"}


# --- Broken supplier links -------------------------------------------------

def _mapping(options, rows, pairs, supplier="s3"):
    """options: ids of our options; rows: {variant: [value per option]}; pairs: {(option, value): (theirs, value)}."""
    return {"mapping_type": "Basic", "sales_product_title": "Bowl", "mapping": [
        {"sales_product_variant_id": vid, "sales_product_variant_name": " / ".join(values), "sales_product_variant_options": [
            {"option_id": o, "option_value_id": v, "option_value_name": v} for o, v in zip(options, values)]}
        for vid, values in rows.items()],
        "basic_option_maps": [{"supplier_platform_id": "ali", "supplier_product_id": supplier, "option_pairs": [
            {"sales_option_id": o, "sales_option_value_id": v, "supplier_option_id": so, "supplier_option_value_id": sv}
            for (o, v), (so, sv) in pairs.items()]}]}


def _detail(**options):
    """One variant per combination: _detail(color={"1": "Red"}, plug={"9": "USB"})."""
    from itertools import product
    return {"supplier_product_title": "Theirs", "supplier_product_option_list": [
        {"supplier_product_option_id": o, "supplier_product_option_value_list": [
            {"supplier_product_option_value_id": i, "supplier_product_option_value_name": n} for i, n in values.items()]}
        for o, values in options.items()],
        "supplier_product_variant_list": [
            {"supplier_product_variant_id": ";".join(i for i, _ in combo), "supplier_product_variant_name": "-".join(n for _, n in combo),
             "supplier_product_variant_options": [n for _, n in combo], "supplier_product_variant_inventory_quantity": 6}
            for combo in product(*(v.items() for v in options.values()))]}


COLOUR = {("c", "Red"): ("color", "1"), ("c", "Blue"): ("color", "2")}


@pytest.mark.parametrize("mapping, detail, expected", [
    # renamed, only words added
    (_mapping(["c"], {"31": ["Lotus bowl"]}, {("c", "Lotus bowl"): ("color", "1")}), _detail(color={"1": "Lotus singing bowl"}), {"31": "1"}),
    # the supplier dropped a choice of which we only ever had one
    (_mapping(["c", "p"], {"31": ["Red", "USB"]}, {**COLOUR, ("p", "USB"): ("plug", "9")}), _detail(color={"1": "RED"}), {"31": "1"}),
    # ... but not one our customers choose between
    (_mapping(["c", "p"], {"31": ["Red", "USB"], "32": ["Red", "EU"]}, {**COLOUR, ("p", "USB"): ("plug", "9")}), _detail(color={"1": "Red"}), None),
    # the same id now names something else, or a different amount
    (_mapping(["c"], {"31": ["Red"]}, COLOUR), _detail(color={"1": "Pink"}), None),
    (_mapping(["c"], {"31": ["Red"]}, COLOUR), _detail(color={"1": "Red 2pcs"}), None),
    (_mapping(["c"], {"31": ["box"]}, {("c", "box"): ("color", "1")}), _detail(color={"1": "no box"}), None),
    # two could be meant
    (_mapping(["c"], {"31": ["Red"]}, COLOUR), _detail(color={"1": "Dark red", "3": "Light red"}), None),
    # one option is clear and one is gone: the listing may be another product now
    (_mapping(["c"], {"31": ["Red"], "32": ["Blue"]}, COLOUR), _detail(color={"1": "Red"}), None),
    # the supplier added a choice we never offered
    (_mapping(["c"], {"31": ["Red"]}, COLOUR), _detail(color={"1": "Red"}, size={"5": "S", "6": "L"}), None),
])
async def test_only_unmistakable_matches_are_clear(mapping, detail, expected):
    assert supplier_links.clear_matches(mapping, detail) == expected


async def test_sync_relinks_a_clear_match_and_reads_the_new_stock(fake, se_db):
    fake.mappings["d3"] = _mapping(["c"], {"31": ["Red"]}, COLOUR)
    fake.details["s3"] = _detail(color={"1": "Dark red"})
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 1
    [call] = fake.links
    [link] = call["mapping"][0]["mappings"]
    assert (call["mapping_type"], link["supplier_product_variant_id"], link["is_default"]) == ("Basic", "1", True)
    assert link["supplier_product_variant_options"] == [{"option_id": "color", "option_value_id": "1"}]
    row = (await supplier_stock.list_stock(se_db))["3"]
    assert (row["quantities"], row["listing"], row["fix"]) == ({"31": 6}, "", {})
    assert fake.updates == [{"21": 0}]   # product 2 is gone; the relinked one keeps its stock


async def test_a_link_dsers_did_not_keep_is_not_reported_as_fixed(fake, se_db):
    fake.mappings["d3"] = _mapping(["c"], {"31": ["Red"]}, COLOUR)
    fake.details["s3"] = _detail(color={"1": "Red"})
    fake.keeps_links = False
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 0
    assert len(fake.links) == 1   # tried once, never repeated


@pytest.fixture
def model(monkeypatch):
    """The local model: answers with `replies`, counting how often it is asked."""
    class Model:
        asked, matches = 0, [{"option": 1, "supplier_option": 1, "reason": "Both red."}]

        same, compared = True, 0

        async def structured(self, task, request, schema, *, ctx, postprocess=None, **_):
            if postprocess is None:
                self.compared += 1
                return schema.model_validate({"same_product": self.same, "difference": "Six tubes."}), None
            self.asked += 1
            answer = schema.model_validate({"matches": self.matches})
            postprocess(answer)
            return answer, None

    model = Model()
    monkeypatch.setattr(supplier_links, "get_router", lambda ctx: model)
    return model


async def test_unclear_match_waits_for_approval(fake, se_db, model):
    fake.mappings["d3"] = _mapping(["c"], {"31": ["Red"]}, COLOUR)
    fake.details["s3"] = _detail(color={"7": "Crimson", "8": "Green"})
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.sync_supplier_stock(se_db)
    assert not fake.links and model.asked == 1   # asked again only when the options change
    fix = (await suppliers.supplier_views(se_db))["3"]["fix"]
    assert (fix["kind"], fix["options"][0]["suggested"], fix["options"][0]["reason"]) == ("options", "7", "Both red.")

    for supplier, links in (("s3", {}), ("s3", {"31": "99"}), ("s3", {"99": "7"}), ("other", {"31": "7"})):
        with pytest.raises(ValidationError):
            await suppliers.approve_links(se_db, "3", supplier, links)
    fake.details["s3"] = _detail(color={"7": "Black", "8": "Green"})   # renamed after the owner saw it
    with pytest.raises(ValidationError):
        await suppliers.approve_links(se_db, "3", "s3", {"31": "7"})
    assert not fake.links
    fake.details["s3"] = _detail(color={"7": "Crimson", "8": "Green"})
    await suppliers.approve_links(se_db, "3", "s3", {"31": "8"})   # the owner overrules the model
    assert fake.links[0]["mapping"][0]["mappings"][0]["supplier_product_variant_id"] == "8"
    assert (await suppliers.supplier_views(se_db))["3"]["fix"] is None


async def test_products_page_shows_the_newest_supplier_choice(fake, se_db):
    from db.social_engine import jobs
    from routes.social_engine import content

    await suppliers.sync_supplier_stock(se_db)
    for supplier in ("s8", "s9"):
        await content.supplier_choice(content.SupplierChoiceRequest(store_id=se_db, product_id="2", supplier_product_id=supplier))
        job = await jobs.claim_next(owner="w", lease_seconds=60)
        if supplier == "s8":
            await jobs.fail(job["id"], "w", error_type="X", error="boom")
            async with jobs.connect() as conn:
                await conn.execute("UPDATE social_jobs SET created_at=created_at-5")
                await conn.commit()
    views = {row["product_id"]: row["supplier"] for row in (await content.products(store_id=se_db))["products"]}
    assert views["2"]["choice"] == {"supplier_product_id": "s9", "status": "running", "error": ""}
    assert "choice" not in views["1"]


async def test_model_that_invents_or_fails_leaves_the_choice_open(fake, se_db, model):
    fake.mappings["d3"] = _mapping(["c"], {"31": ["Red"]}, COLOUR)
    fake.details["s3"] = _detail(color={"7": "Crimson"})
    model.matches = [{"option": 1, "supplier_option": 5}]
    await suppliers.sync_supplier_stock(se_db)
    fix = (await supplier_stock.list_stock(se_db))["3"]["fix"]
    assert fix["options"][0]["suggested"] == "" and len(fix["choices"]) == 1 and not fake.links


async def test_dead_listing_offers_suppliers_and_moves_the_whole_product(fake, se_db, model):
    fake.products["d2"] = (["21", "22"], {}, "s2")
    fake.mappings["d2"] = _mapping(["c"], {"21": ["Red"], "22": ["Blue"]}, COLOUR, supplier="s2")
    await suppliers.sync_supplier_stock(se_db)
    fix = (await supplier_stock.list_stock(se_db))["2"]["fix"]
    assert [s["product_id"] for s in fix["suppliers"]] == ["s9"]
    assert fix["suppliers"][0]["delivery"] == "to GB: 1.41 USD, 2–7 days from UK"
    fake.details["s9"] = _detail(color={"1": "Red"})
    with pytest.raises(ValidationError):
        await suppliers.choose_supplier(se_db, "2", "s8")
    await suppliers.choose_supplier(se_db, "2", "s9")
    await suppliers.sync_supplier_stock(se_db)   # keeps the owner's choice
    assert not fake.links
    await suppliers.approve_links(se_db, "2", "s9", {"21": "1"})
    assert [(c["sales_product_variant_id"], len(c["mappings"])) for c in fake.links[0]["mapping"]] == [("21", 1), ("22", 0)]
    assert fake.updates[-1] == {"21": 6, "22": 0}


def test_option_pairs_line_our_choices_up_with_the_suppliers():
    detail = _detail(size={"5": "S", "6": "L"}, color={"1": "Red", "2": "Blue"}, plug={"9": "USB"})
    mapping = _mapping(["c", "s"], {"31": ["Red", "S"], "32": ["Red", "L"], "33": ["Blue", "S"]}, {})
    pairs = supplier_links.option_pairs(mapping, detail, {"31": "5;1;9", "32": "6;1;9", "33": "5;2;9"}, replace=True)
    assert {(p["sales_option_value_id"], p["supplier_option_id"], p["supplier_option_value_id"]) for p in pairs} == {
        ("Red", "color", "1"), ("Blue", "color", "2"), ("S", "size", "5"), ("L", "size", "6")}
    # a choice of ours the supplier no longer has, and a new link that contradicts one that still works
    with pytest.raises(ValidationError):
        supplier_links.option_pairs(_mapping(["c", "p"], {"31": ["Red", "USB"]}, {}), _detail(color={"1": "Red"}), {"31": "1"}, replace=False)
    mapping = _mapping(["c", "s"], {"31": ["Red", "S"], "32": ["Red", "L"], "33": ["Blue", "S"]}, {})
    for vid, size in (("31", "5"), ("32", "6")):
        next(r for r in mapping["mapping"] if r["sales_product_variant_id"] == vid)["mappings"] = [{
            "is_default": True, "supplier_product_variant_options": [
                {"option_id": "size", "option_value_id": size}, {"option_id": "color", "option_value_id": "1"},
                {"option_id": "plug", "option_value_id": "9"}]}]
    assert supplier_links.option_pairs(mapping, detail, {"33": "5;2;9"}, replace=False)
    with pytest.raises(ValidationError):
        supplier_links.option_pairs(mapping, detail, {"33": "6;2;9"}, replace=False)


async def test_used_up_daily_limit_stops_the_check_until_it_resets(fake, se_db):
    await suppliers.sync_supplier_stock(se_db)
    fake.broken.add("d1")
    fake.error = ('{"code":"RATE_LIMITED","message":"quota","rate_limit":{"limit":500,"reset_at":"2099-01-01T00:00:00Z"}}')
    fake.calls.clear()
    with pytest.raises(RateLimited) as stopped:
        await suppliers.sync_supplier_stock(se_db)
    assert stopped.value.retry_at == 4070908800 + 60 and "500 requests" in stopped.value.message
    assert fake.calls.count("get_managed_store_product") == 1   # doesn't keep asking
    assert len(await supplier_stock.list_stock(se_db)) == 3


async def test_a_product_whose_supplier_is_gone_comes_off_sale_until_it_has_one(fake, se_db):
    await product_store.upsert_product(se_db, {"product_id": "2", "title": "Wrap", "handle": "w", "available": True,
                                               "variants": [_variant("21", "One", 9)]})
    await suppliers.sync_supplier_stock(se_db)
    assert fake.updates == [{"21": 0}]            # 3's supplier still sells, so it is left alone
    assert (await suppliers.supplier_views(se_db))["2"]["listing"] == "gone"

    fake.products["d2"], fake.listings["s2"] = (["21"], {"21": 5}, "s2"), "OnSelling"
    fake.updated = 0                              # DSers refuses: tried again at the next check
    await suppliers.sync_supplier_stock(se_db)
    fake.updated = None
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.sync_supplier_stock(se_db)
    assert fake.updates == [{"21": 0}, {"21": 5}, {"21": 5}]
    assert (await suppliers.supplier_views(se_db))["2"]["listing"] == ""


async def test_only_options_the_supplier_has_none_of_are_set_to_0(fake, se_db):
    await product_store.upsert_product(se_db, {"product_id": "1", "title": "Headband", "handle": "h", "available": True,
                                               "variants": [_variant("11", "Grey", 975), _variant("12", "Black", 9)]})
    fake.products["d1"] = (["11", "12"], {"11": 82, "12": 0}, "s1")
    fake.updated = 0                              # DSers refuses: the check still finishes, and tries again next time
    assert (await suppliers.sync_supplier_stock(se_db))["checked"] == 3
    fake.updated = None
    await suppliers.sync_supplier_stock(se_db)
    assert [u for u in fake.updates if "12" in u] == [{"12": 0}, {"12": 0}]


async def test_used_up_requests_still_take_a_gone_product_off_sale(fake, se_db, monkeypatch):
    await product_store.upsert_product(se_db, {"product_id": "2", "title": "Wrap", "handle": "w", "available": True,
                                               "variants": [_variant("21", "One", 9)]})

    async def stop(*args):
        raise RateLimited("used up", retry_at=0)

    monkeypatch.setattr(supplier_links, "repair", stop)
    with pytest.raises(RateLimited):
        await suppliers.sync_supplier_stock(se_db)
    assert fake.updates == [{"21": 0}]
    assert (await supplier_stock.list_stock(se_db))["2"]["listing"] == "gone"


# --- Many products a request ------------------------------------------------

@pytest.fixture
def bulk(fake, monkeypatch):
    """Product 1's links are known after one check, and nothing is due a full read."""
    monkeypatch.setattr(suppliers.math, "ceil", lambda _: 0)
    fake.details["s1"] = {"supplier_product_variant_list": [
        {"supplier_product_variant_id": o, "supplier_product_variant_inventory_quantity": q} for o, q in (("o11", 7), ("o12", 0))]}
    return fake


async def _full_reads(fake, se_db):
    fake.calls.clear()
    await suppliers.sync_supplier_stock(se_db)
    # taking the gone product 2 off sale reads it once more
    return fake.calls.count("get_managed_store_product") - fake.calls.count("update_managed_store_product")


async def test_known_links_are_checked_in_bulk(bulk, se_db):
    assert await _full_reads(bulk, se_db) == 3
    assert await _full_reads(bulk, se_db) == 0   # 2 and 3 have no working link, and nothing changed there
    assert (await supplier_stock.list_stock(se_db))["1"]["quantities"] == {"11": 7, "12": 0}


@pytest.mark.parametrize("change", ["option gone", "listing gone", "other supplier", "new option of ours"])
async def test_a_change_is_read_in_full(bulk, se_db, change):
    await suppliers.sync_supplier_stock(se_db)
    if change == "option gone":
        bulk.details["s1"]["supplier_product_variant_list"].pop()
    elif change == "listing gone":
        bulk.listings["s1"] = "OffLine"
    elif change == "other supplier":
        bulk.products["d1"] = (*bulk.products["d1"][:2], "s7")
    else:
        await product_store.upsert_product(se_db, {"product_id": "1", "title": "Headband", "handle": "h", "available": True,
                                                   "variants": [_variant(v, v, 1) for v in ("11", "12", "13")]})
    assert await _full_reads(bulk, se_db) == 1
    assert (await supplier_stock.list_stock(se_db))["1"]["quantities"] == {"11": 82, "12": 46}


async def test_links_read_longest_ago_are_read_again(fake, se_db):
    assert await _full_reads(fake, se_db) == 3
    assert await _full_reads(fake, se_db) == 1   # the only linked product is always the oldest


# --- Products with no working link ------------------------------------------

@pytest.mark.parametrize("change, looked_into", [
    ("nothing", False), ("unreadable", False), ("listing back", True), ("supplier's options", True),
    ("other supplier", True), ("our options", True), ("a week", True), ("last look failed", True)])
async def test_a_broken_product_waits_until_something_changes(bulk, se_db, monkeypatch, change, looked_into):
    bulk.mappings["d2"] = _mapping(["c"], {"21": ["Blue"]}, {("c", "Blue"): ("color", "9")}, supplier="s2")
    del bulk.products["d3"]
    await suppliers.sync_supplier_stock(se_db)
    before = await _row(se_db)
    assert before["fix"]["suppliers"]
    if change == "unreadable":
        monkeypatch.setattr(bulk, "batch_get_supplier_products", lambda args: {"items": [
            {"request_id": i["request_id"], "status": "success", "detail": {"supplier_product_listing_status": "OnSelling",
                                                                            **bulk.details["s1"]}}
            for i in args["items"] if i["supplier_product_id"] == "s1"]}, raising=False)
    elif change == "listing back":
        bulk.listings["s2"] = "OnSelling"
    elif change == "supplier's options":
        bulk.details["s2"] = _detail(color={"1": "Red"})
    elif change == "other supplier":
        bulk.products["d2"] = (["21"], {}, "s7")
    elif change == "our options":
        await product_store.upsert_product(se_db, {"product_id": "2", "title": "Wrap", "handle": "w", "available": True,
                                                   "variants": [_variant(v, v, 0) for v in ("21", "22")]})
    elif change == "a week":
        monkeypatch.setattr(suppliers.time, "time", lambda now=time.time(): now + 7 * 86400 + 60)
    elif change == "last look failed":
        await supplier_stock.set_broken_state(se_db, "2", "")
    bulk.calls.clear()
    await suppliers.sync_supplier_stock(se_db)
    assert ("get_store_product_mapping" in bulk.calls) == looked_into
    if not looked_into:
        after = await _row(se_db)
        assert not set(bulk.calls) & {"search_ai_mapping_candidates"}
        assert (after["fix"], after["listing"]) == (before["fix"], "gone")


async def test_a_product_with_some_working_options_is_read_every_check(bulk, se_db):
    bulk.products["d2"] = (["21", "22"], {"21": 5}, "s2")
    await product_store.upsert_product(se_db, {"product_id": "2", "title": "Wrap", "handle": "w", "available": True,
                                               "variants": [_variant(v, v, 1) for v in ("21", "22")]})
    await suppliers.sync_supplier_stock(se_db)
    bulk.products["d2"] = (["21", "22"], {"21": 3}, "s2")
    await suppliers.sync_supplier_stock(se_db)
    assert (await _row(se_db))["quantities"] == {"21": 3}


async def test_check_now_reads_one_product_in_full(bulk, se_db):
    from db.social_engine import jobs, observability
    from routes.social_engine import content

    await suppliers.sync_supplier_stock(se_db)
    full_check = await observability.get_state(suppliers.LAST_CHECK + se_db)
    await observability.set_state(suppliers.LAST_CHECK + se_db, 5)
    bulk.products["d2"] = (["21"], {"21": 4}, "s2")   # relinked by hand in DSers
    bulk.calls.clear()
    await content.supplier_check(content.SupplierCheckRequest(store_id=se_db, product_id="2"))
    page = await content.products(store_id=se_db)
    assert {r["product_id"]: r["supplier"].get("check", {}).get("status") for r in page["products"]} == {
        "1": None, "2": "queued", "3": None}
    [job] = await jobs.list_jobs(job_type="catalog.supplier_check")
    assert job["payload"] == {"product_id": "2"}
    assert (await suppliers.sync_supplier_stock(se_db, only="2"))["checked"] == 1
    assert (await _row(se_db))["quantities"] == {"21": 4}
    assert set(await supplier_stock.list_stock(se_db)) == {"1", "2", "3"}
    assert full_check and await observability.get_state(suppliers.LAST_CHECK + se_db) == 5   # not a check of the whole shop
    with pytest.raises(NotFoundError):
        await content.supplier_check(content.SupplierCheckRequest(store_id=se_db, product_id="99"))


# --- A new supplier without asking -----------------------------------------

@pytest.fixture
def same_product(fake, model, monkeypatch):
    """Product 2's listing is gone, and s9 sells it for 15 USD (12 GBP) + 1.41 USD delivery."""
    fake.mappings["d2"] = {**_mapping(["c"], {"21": ["Blue"]}, {("c", "Blue"): ("color", "9")}, supplier="s2"),
                           "sales_product_main_image_url": "https://cdn.shopify.com/ours.png"}
    fake.details["s9"] = _detail(color={"1": "B 4 Tube", "2": "B 6 Tube"})
    for variant in fake.details["s9"]["supplier_product_variant_list"]:
        variant |= {"supplier_product_variant_price_amount": "15", "supplier_product_variant_currency": "USD"}
    fake.costs = {"21": (40.0, 11.0, "GBP")}
    fake.photos = ["photo"]

    async def photos(ctx, urls):
        return fake.photos

    async def costs(self, product_id):
        return fake.costs

    monkeypatch.setattr(supplier_links, "_photos", photos)
    monkeypatch.setattr(supplier_cost.ShopifyCatalogClient, "variant_costs", costs)
    se_http.TRANSPORT_OVERRIDES["ecb"] = httpx.MockTransport(lambda request: httpx.Response(
        200, text="<Cube currency='USD' rate='1.25'/><Cube currency='GBP' rate='1.0'/>"))
    return fake


async def test_the_same_product_elsewhere_replaces_a_dead_listing(same_product, se_db):
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 1
    [call] = same_product.links
    [link] = call["mapping"][0]["mappings"]
    assert (link["supplier_product_id"], link["supplier_product_variant_id"]) == ("s9", "1")
    assert same_product.updates[-1] == {"21": 6}   # back on sale
    row = (await supplier_stock.list_stock(se_db))["2"]
    assert (row["quantities"], row["listing"], row["fix"]) == ({"21": 6}, "", {})


@pytest.mark.parametrize("doubt", ["photo", "no photos", "option", "dearer", "cost unknown", "delivery", "no rate"])
async def test_any_doubt_leaves_the_choice_to_the_owner(same_product, se_db, model, doubt):
    if doubt == "photo":
        model.same = False
    elif doubt == "no photos":
        same_product.photos = []
    elif doubt == "option":
        model.matches = [{"option": 1, "supplier_option": 0, "reason": "Two pieces."}]
    elif doubt == "dearer":
        same_product.costs = {"21": (40.0, 9.0, "GBP")}
    elif doubt == "cost unknown":
        same_product.costs = {}
    elif doubt == "delivery":
        same_product.costs = {"21": (5.0, 11.0, "GBP")}
    else:
        se_http.TRANSPORT_OVERRIDES["ecb"] = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))
    for _ in range(2):
        assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 0
    assert not same_product.links
    assert model.compared == (0 if doubt == "no photos" else 1)   # one look per listing
    [supplier] = (await supplier_stock.list_stock(se_db))["2"]["fix"]["suppliers"]
    assert supplier["product_id"] == "s9" and supplier.get("difference") == {"photo": "Six tubes.", "no photos": None}.get(doubt, "")


async def test_choosing_the_same_product_links_it_at_once(same_product, se_db, model):
    costs, same_product.costs = same_product.costs, {}
    await suppliers.sync_supplier_stock(se_db)
    same_product.costs = costs
    await suppliers.choose_supplier(se_db, "2", "s9")
    row = (await supplier_stock.list_stock(se_db))["2"]
    assert same_product.updates == [{"21": 0}, {"21": 6}]
    assert len(same_product.links) == 1 and (row["quantities"], row["fix"]) == ({"21": 6}, {})


def test_the_page_lists_the_picked_supplier_and_the_same_product_first():
    found = [{"product_id": str(n), "same": n == 8} for n in range(10)]
    shown = supplier_links.shown_fix({"suppliers": found, "supplier": {"product_id": "9"}})["suppliers"]
    assert [s["product_id"] for s in shown] == ["9", "8", "0", "1", "2"]


@pytest.mark.parametrize("markets, quote, moved", [
    (["GB"], {}, True),
    (["GB"], {"ship_from": "CN", "max_days": 7}, True),       # from abroad, but quick
    (["GB"], {"ship_from": "CN", "max_days": 8}, False),
    (["US"], {"ship_from": "US", "max_days": 13}, True),
    (["US"], {"ship_from": "US", "max_days": 21}, False),
    (["GB", "US"], {"ship_from": "CN", "max_days": 7}, True),
    (["GB", "US"], {"ship_from": "US", "max_days": 10}, False),
])
async def test_a_new_supplier_must_be_fast_where_the_product_is_sold(same_product, se_db, markets, quote, moved):
    await product_store.set_product_markets(se_db, {"2": markets})
    same_product.quote = quote
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == int(moved)
    assert same_product.shipped_to == markets
    if not moved:
        [supplier] = (await supplier_stock.list_stock(se_db))["2"]["fix"]["suppliers"]
        assert supplier["fast"] is False and supplier["delivery"].count("days from") == len(markets)


def test_a_listing_is_gone_only_when_no_country_we_sell_in_has_it():
    pair, on, off = ("ali", "s"), {"supplier_product_listing_status": "OnSelling"}, {"supplier_product_listing_status": "OffLine"}
    state = lambda *seen: suppliers._listing_state([pair], suppliers._listings_in([{pair: d} if d else {} for d in seen], [pair]))
    assert [state(off, on), state(off, off), state(off, None), state(on)] == ["relink", "gone", "", "relink"]


# --- A supplier that sold out ----------------------------------------------

@pytest.fixture
async def sold_out(same_product, se_db):
    """Product 2's supplier still lists it but has none, as the shop shows; s9 has 10 of the option that matches."""
    await product_store.upsert_product(se_db, {"product_id": "2", "title": "Ankle wrap", "handle": "Ankle wrap",
                                               "available": True, "variants": [_variant("21", "1pc", 0)]})
    same_product.products["d2"] = (["21"], {"21": 0}, "s2")
    same_product.listings["s2"] = "OnSelling"
    same_product.mappings["d2"]["mapping"][0]["mappings"] = [
        {"is_default": True, "supplier_platform_id": "ali", "supplier_product_id": "s2", "supplier_product_variant_id": "o21"}]
    _stock_at_s9(same_product, 10)
    return same_product


def _stock_at_s9(fake, quantity):
    for variant in fake.details["s9"]["supplier_product_variant_list"]:
        variant["supplier_product_variant_inventory_quantity"] = quantity


async def _row(se_db, product_id="2"):
    return (await supplier_stock.list_stock(se_db))[product_id]


async def test_sold_out_at_two_checks_running_moves_to_a_supplier_with_stock(sold_out, se_db):
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 0
    assert "search_ai_mapping_candidates" not in sold_out.calls   # it may be back tomorrow
    assert (await suppliers.sync_supplier_stock(se_db))["relinked"] == 1
    assert sold_out.links[0]["mapping"][0]["mappings"][0]["supplier_product_id"] == "s9"
    row = await _row(se_db)
    assert (row["quantities"], row["listing"], row["fix"]) == ({"21": 6}, "", {})
    assert sold_out.updates == [{"21": 6}]


async def test_too_little_stock_is_offered_and_the_offer_lasts_until_stock_returns(sold_out, se_db):
    _stock_at_s9(sold_out, 9)
    sold_out.details["s2"] = {"supplier_product_variant_list": [
        {"supplier_product_variant_id": "o21", "supplier_product_variant_inventory_quantity": 0}]}
    for _ in range(3):
        await suppliers.sync_supplier_stock(se_db)
    fix = (await suppliers.supplier_views(se_db))["2"]["fix"]
    assert fix["sold_out"] and [s["product_id"] for s in fix["suppliers"]] == ["s9"] and not sold_out.links
    assert sold_out.calls.count("search_ai_mapping_candidates") == 1   # not again for 14 days

    sold_out.products["d2"] = (["21"], {"21": 5}, "s2")
    sold_out.details["s2"]["supplier_product_variant_list"][0]["supplier_product_variant_inventory_quantity"] = 5
    await suppliers.sync_supplier_stock(se_db)
    assert (await _row(se_db))["fix"] == {}


async def test_an_offer_does_not_cost_a_full_read_every_check(bulk, sold_out, se_db):
    _stock_at_s9(sold_out, 9)
    sold_out.details["s2"] = {"supplier_product_variant_list": [
        {"supplier_product_variant_id": "o21", "supplier_product_variant_inventory_quantity": 0}]}
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.sync_supplier_stock(se_db)
    assert (await _row(se_db))["fix"]["sold_out"]
    assert await _full_reads(sold_out, se_db) == 0


async def test_choosing_a_supplier_for_a_sold_out_product_puts_it_back_on_sale(sold_out, se_db):
    _stock_at_s9(sold_out, 9)
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.choose_supplier(se_db, "2", "s9")   # too little to move unasked: the owner approves the options
    assert not sold_out.links and (await _row(se_db))["fix"]["sold_out"]
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.approve_links(se_db, "2", "s9", {"21": "1"})
    assert sold_out.updates == [{"21": 6}] and (await _row(se_db))["fix"] == {}


async def test_searched_again_after_two_weeks(sold_out, se_db):
    sold_out.quote = {"ship_from": "CN", "max_days": 30}
    await suppliers.sync_supplier_stock(se_db)
    await suppliers.sync_supplier_stock(se_db)
    async with supplier_stock.connect() as conn:
        await conn.execute("UPDATE social_supplier_stock SET searched_at=searched_at-14*86400")
        await conn.commit()
    await suppliers.sync_supplier_stock(se_db)
    assert sold_out.calls.count("search_ai_mapping_candidates") == 2


@pytest.mark.parametrize("why", ["draft", "advanced mapping", "own supplier", "requests used", "limit hit"])
async def test_sold_out_products_left_alone(sold_out, se_db, monkeypatch, why):
    await suppliers.sync_supplier_stock(se_db)
    if why == "draft":
        await product_store.upsert_product(se_db, {"product_id": "2", "title": "Wrap", "handle": "w", "status": "DRAFT",
                                                   "available": False, "variants": [_variant("21", "One", 0)]})
    elif why == "advanced mapping":
        sold_out.mappings["d2"]["mapping_type"] = "Advanced"
    elif why == "own supplier":   # it still has other options in stock, so DSers offers it back
        row = sold_out.mappings["d2"]["mapping"][0]["mappings"][0]
        row["supplier_product_id"] = "s9"
        sold_out.mappings["d2"]["basic_option_maps"] = []
    elif why == "requests used":
        async def used(**_):
            return 300
        monkeypatch.setattr(suppliers.observability, "count_api_calls", used)
    else:
        async def stop(*args):
            raise RateLimited("used up", retry_at=0)
        monkeypatch.setattr(supplier_links, "replace_sold_out", stop)
    result = await suppliers.sync_supplier_stock(se_db)   # the check itself still finishes
    assert result["checked"] == 3 and result["relinked"] == 0
    assert not sold_out.links and (await _row(se_db))["fix"] == {}


def test_fully_sold_out_and_longest_unsearched_products_go_first():
    day = 86400
    rows = {"part": ({"a": 0, "b": 4}, 0), "new": ({"a": 0}, 5 * day), "old": ({"a": 0}, 2 * day),
            "recent": ({"a": 0}, 99 * day), "fine": ({"a": 3}, 0), "once": ({"a": 0}, 0)}
    stored = {p: {"quantities": q, "searched_at": at} for p, (q, at) in rows.items()}
    before = {**stored, "once": {"quantities": {"a": 2}}}
    assert suppliers._sold_out_due(before, stored, set(rows), now=100 * day, retry_days=14) == ["old", "new", "part"]
