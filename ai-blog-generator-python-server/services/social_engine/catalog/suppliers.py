"""What suppliers really have, read from DSers, next to what the shop says it has."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from collections import defaultdict
from typing import Any, Awaitable, Callable

from db.social_engine import observability
from db.social_engine import products as product_store
from db.social_engine import supplier_stock as stock_store

from ..activity import record
from ..context import StoreContext, load_store_context
from ..errors import ExternalServiceError, NotFoundError, RateLimited, ValidationError
from . import supplier_links
from .dsers import DsersClient, is_connected

logger = logging.getLogger("ai_blog_server.social_engine.suppliers")

LAST_CHECK = "supplier_check:"   # + store id: when every product was last checked
PROBLEM_STATES = frozenset({"selling_unavailable", "unavailable"})


def supplier_view(product: dict, stock: dict | None) -> dict | None:
    """Shop and supplier stock per option, and what is wrong. None = DSers hasn't been checked for it.

    `quantities` has no entry for an option DSers finds no supplier for; such an option can't be ordered.
    """
    if stock is None:
        return None
    quantities = stock["quantities"]
    options, states = [], set()
    for variant in product.get("variants") or []:
        shop, supplier, sells = variant.get("inventory_quantity"), quantities.get(str(variant["id"])), variant["available"]
        if not supplier:
            state = "selling_unavailable" if sells else "unavailable"
        elif not sells:
            state = "could_sell"
        else:
            state = "shop_too_high" if (shop or 0) > supplier else "ok"
        states.add(state)
        options.append({"title": variant["title"], "shop": shop, "supplier": supplier, "state": state})
    order = ("selling_unavailable", "unavailable", "could_sell", "shop_too_high", "ok")
    options.sort(key=lambda option: order.index(option["state"]))
    return {
        "state": next((state for state in order if state in states), "ok"),
        "options": options, "listing": stock["listing"], "fix": supplier_links.shown_fix(stock["fix"]) or None, "checked_at": stock["checked_at"],
        "can_match": bool(quantities) and any(o["shop"] != (o["supplier"] or 0) for o in options),
        "can_zero": "selling_unavailable" in states,
    }


async def supplier_views(store_id: str) -> dict[str, dict]:
    """product id → view, for every active product DSers has been checked for."""
    stock = await stock_store.list_stock(store_id)
    if not stock:
        return {}
    return {product["product_id"]: supplier_view(product, stock[product["product_id"]])
            for product in await product_store.list_products(store_id, limit=1000) if product["product_id"] in stock}


async def _dsers_store_id(api: DsersClient, ctx: StoreContext) -> str:
    shop = ctx.store_config.myshopify_domain.split(".")[0]
    for store in (await api.call("list_stores", {"view": "account_context"})).get("stores") or []:
        if store.get("sales_store_id") == shop:
            return str(store["dsers_store_id"])
    return ""


async def _managed_products(api: DsersClient, dsers_store: str) -> list[dict]:
    items: list[dict] = []
    cursor = ""
    while True:
        page = await api.call("list_managed_store_products", {
            "dsers_store_id": dsers_store, "page_size": 100, **({"cursor": cursor} if cursor else {})})
        items += page.get("items") or []
        cursor = (page.get("pagination") or {}).get("next_cursor") or ""
        if not cursor or not page["pagination"].get("has_more"):
            return items


def _quantities(detail: dict) -> dict[str, int]:
    return {str(row["sales_product_variant_id"]): int(row["sales_product_variant_effective_supplier_inventory_quantity"])
            for row in detail.get("sales_product_variant_effective_supplier_inventory_list") or []}


def _listings_in(countries: list[dict[tuple[str, str], dict]], pairs: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """Each listing as seen from the countries we sell in: from one where it sells, else only when all could be read."""
    out = {}
    for pair in pairs:
        seen = [details[pair] for details in countries if pair in details]
        selling = [d for d in seen if d.get("supplier_product_listing_status") == "OnSelling"]
        if selling or len(seen) == len(countries):
            out[pair] = (selling or seen)[0]
    return out


def _listing_state(pairs: list[tuple[str, str]], details: dict[tuple[str, str], dict]) -> str:
    """For a product with no supplier number: is the listing still selling where we sell it ("relink") or gone?

    DSers also loses the number when a product is set to price for a country the supplier doesn't ship to.
    """
    found = {("relink" if details[p].get("supplier_product_listing_status") == "OnSelling" else "gone")
             if p in details else "" for p in pairs}
    return "relink" if "relink" in found else "gone" if found == {"gone"} else ""


def _broken_state(pairs: list[tuple[str, str]], details: dict[tuple[str, str], dict], ours: set[str],
                  sold_in: list[str]) -> str:
    """Changes when looking into a broken product again could end differently. "" when a listing couldn't be read."""
    if set(details) != set(pairs):
        return ""
    listings = [[*pair, details[pair].get("supplier_product_listing_status"),
                 sorted([v["supplier_product_variant_id"], v.get("supplier_product_variant_name") or ""]
                        for v in details[pair].get("supplier_product_variant_list") or [])] for pair in sorted(pairs)]
    return hashlib.sha256(json.dumps([listings, sorted(ours), sorted(sold_in)]).encode()).hexdigest()


def _supplier_pairs(item: dict) -> list[tuple[str, str]]:
    return [(str(s["supplier_platform_id"]), str(s["supplier_product_id"]))
            for s in item.get("mapped_supplier_product_list") or []]


def _links(item: dict, detail: dict) -> dict:
    """What bulk checks need: which supplier option each of ours is linked to, when one listing supplies them all."""
    pairs = _supplier_pairs(item)
    rows = detail.get("primary_supplier_product_variant_mapping_list") or []
    options = {str(r["sales_product_variant_id"]): str(r["supplier_product_variant_id"]) for r in rows}
    simple = {str(r["sales_product_variant_id"]): int(r["supplier_product_variant_inventory_quantity"]) for r in rows}
    if (len(pairs) != 1 or detail.get("product_mapping_type") != "MapBas"
            or detail.get("secondary_supplier_product_variant_mapping_list")
            or not options or simple != _quantities(detail)
            or set(options) != {str(v["sales_product_variant_id"]) for v in detail["sales_product_variant_list"]}):
        return {}
    country = detail["sales_product_ship_to_country_code"]   # DSers counts the stock that ships there
    return {"supplier": list(pairs[0]), "country": "GB" if country == "UK" else country, "options": options}


async def _bulk_quantities(api: DsersClient, managed: list[dict], stored: dict[str, dict],
                           variants_of: dict[str, set[str]], full_read_checks: int) -> dict[str, dict[str, int]]:
    """{DSers id: {our option: supplier stock}} read ten products a request, for products whose links we know.

    The products read in full longest ago are left out, a few every check, so a link changed by hand in DSers is
    noticed within `full_read_checks` checks.
    """
    items = {str(i["dsers_product_id"]): i for i in managed}
    known = [row for product_id, row in stored.items()
             if row["links"] and (not row["fix"] or row["fix"].get("sold_out")) and row["dsers_product_id"] in items
             and set(row["links"]["options"]) == variants_of.get(product_id)
             and _supplier_pairs(items[row["dsers_product_id"]]) == [tuple(row["links"]["supplier"])]]
    known.sort(key=lambda row: row["links_read_at"])
    known = known[math.ceil(len(known) / full_read_checks):]
    out: dict[str, dict[str, int]] = {}
    for country in sorted({row["links"]["country"] for row in known}):
        rows = [row for row in known if row["links"]["country"] == country]
        details = await supplier_links.supplier_products(api, country, {tuple(r["links"]["supplier"]) for r in rows})
        for row in rows:
            detail = details.get(tuple(row["links"]["supplier"])) or {}
            stock = {v["supplier_product_variant_id"]: int(v["supplier_product_variant_inventory_quantity"])
                     for v in detail.get("supplier_product_variant_list") or []}
            options = row["links"]["options"]
            if detail.get("supplier_product_listing_status") == "OnSelling" and set(options.values()) <= set(stock):
                out[row["dsers_product_id"]] = {ours: stock[theirs] for ours, theirs in options.items()}
    return out


async def _set_stock(api: DsersClient, store_id: str, product_id: str, ids: dict, detail: dict, action: str,
                     why: str = "") -> dict:
    """Write every option's shop stock: 0, or what the supplier has (0 for an option without one)."""
    quantities = _quantities(detail)
    updates = [{"sales_product_variant_id": str(v["sales_product_variant_id"]),
                "sales_product_variant_inventory_quantity":
                    quantities.get(str(v["sales_product_variant_id"]), 0) if action == "match" else 0}
               for v in detail["sales_product_variant_list"]]
    return await _write_stock(api, store_id, product_id, ids, updates, action, why)


async def _write_stock(api: DsersClient, store_id: str, product_id: str, ids: dict, updates: list[dict], action: str,
                       why: str = "") -> dict:
    for start in range(0, len(updates), 100):
        batch = updates[start:start + 100]
        done = await api.call("update_managed_store_product", {
            **ids, "stock_updates": batch, "stock_auto_sync_action": "keep"}, writes=True)
        if done.get("stock_variants_updated") != len(batch):
            raise ExternalServiceError(
                "dsers", f"DSers changed {done.get('stock_variants_updated')} of {len(batch)} options. "
                "Check the product in Shopify.", status_code=None)
    total = sum(u["sales_product_variant_inventory_quantity"] for u in updates)
    await record(store_id, "catalog", product_id, f"Shop stock set to {total} ({why or action}) through DSers",
                 stage="catalog.suppliers", data={"action": action, "updates": updates})
    return {"options": len(updates), "total": total}


async def _auto_stock(api: DsersClient, store_id: str, product_id: str, ids: dict, action: str, why: str) -> bool:
    """Take a product off sale while its supplier is gone, or put it back. False when DSers refused; tried again next check."""
    try:
        detail = await api.call("get_managed_store_product", ids)
        await _set_stock(api, store_id, product_id, ids, detail, action, why)
        return True
    except RateLimited:
        raise
    except ExternalServiceError as exc:
        logger.warning("Shop stock of product %s could not be set (%s): %s", product_id, why, exc,
                       extra={"store_id": store_id})
        return False


async def _zero_sold_out(api: DsersClient, store_id: str, dsers_store: str, products: list[dict],
                         stored: dict[str, dict]) -> None:
    """Take options off sale that their supplier has none of. DSers' own stock updates normally did it already."""
    for product in products:
        product_id = str(product["product_id"])
        row = stored.get(product_id) or {"quantities": {}}
        updates = [{"sales_product_variant_id": str(v["id"]), "sales_product_variant_inventory_quantity": 0}
                   for v in product.get("variants") or []
                   if (v.get("inventory_quantity") or 0) > 0 and row["quantities"].get(str(v["id"])) == 0]
        if not updates:
            continue
        try:
            await _write_stock(api, store_id, product_id, {"dsers_store_id": dsers_store,
                               "dsers_product_id": row["dsers_product_id"]}, updates, "zero", "supplier has none")
        except RateLimited:
            raise
        except ExternalServiceError as exc:
            logger.warning("Sold-out options of product %s could not be set to 0: %s", product_id, exc,
                           extra={"store_id": store_id})


async def _save_fresh(api: DsersClient, store_id: str, product_id: str, dsers_store: str, dsers_id: str, *,
                      was_gone: bool) -> None:
    ids = {"dsers_store_id": dsers_store, "dsers_product_id": dsers_id}
    detail = await api.call("get_managed_store_product", ids)
    # "gone" is kept until the shop stock is back, so the next check tries again
    await stock_store.save_stock(store_id, product_id, dsers_id, _quantities(detail), links={},
                                 listing="gone" if was_gone else "")
    if was_gone and await _auto_stock(api, store_id, product_id, ids, "match", "new supplier"):
        await stock_store.set_listings(store_id, {product_id: ""})


async def _off_sale(store_id: str, product_id: str) -> bool:
    """Is it waiting for a new supplier, so its shop stock must be set when it has one?"""
    row = (await stock_store.list_stock(store_id)).get(product_id, {})
    return row.get("listing") == "gone" or bool(row.get("fix", {}).get("sold_out"))


def _sold_out_due(before: dict[str, dict], stored: dict[str, dict], products: set[str], *, now: int,
                  retry_days: int) -> list[str]:
    """Products with an option the supplier had none of at this check and the last, not looked up lately. The ones with
    nothing left to sell come first, then those looked up longest ago."""
    def sold_out(product_id: str) -> bool:
        last = before.get(product_id, {}).get("quantities") or {}
        return any(q == 0 and last.get(option) == 0 for option, q in stored[product_id]["quantities"].items())

    due = [p for p in products if p in stored and stored[p]["searched_at"] <= now - retry_days * 86400 and sold_out(p)]
    return sorted(due, key=lambda p: (any(stored[p]["quantities"].values()), stored[p]["searched_at"], p))


async def _replace_sold_out(api: DsersClient, ctx: StoreContext, dsers_store: str, due: list[str], stored: dict[str, dict],
                            sold_in: dict[str, list[str]], heartbeat: Callable[[], Awaitable[Any]] | None) -> int:
    """Look for other suppliers, as far as today's requests allow. Returns how many products moved."""
    moved, limits = 0, ctx.settings.catalog
    now = int(time.time())
    for product_id in due[:limits.sold_out_searches]:
        if await observability.count_api_calls(service="dsers", since=now - now % 86400) >= limits.dsers_optional_requests:
            logger.info("No more supplier searches today: DSers' requests are kept for the stock check and the owner")
            break
        if heartbeat:
            await heartbeat()
        dsers_id = stored[product_id]["dsers_product_id"]
        await stock_store.set_searched(ctx.store_id, product_id)   # first, so one that fails doesn't block the others
        try:
            if await supplier_links.replace_sold_out(api, ctx, product_id, dsers_id, sold_in[product_id]):
                moved += 1
                await _save_fresh(api, ctx.store_id, product_id, dsers_store, dsers_id, was_gone=True)
        except RateLimited:   # the check itself is done, and running it again would cost far more
            logger.warning("DSers' daily requests ran out while looking for suppliers")
            break
        except (ExternalServiceError, ValidationError) as exc:
            logger.warning("No new supplier for sold-out DSers product %s: %s", dsers_id, exc)
    return moved


async def approve_links(store_id: str, product_id: str, supplier_product: str, links: dict[str, str]) -> None:
    ctx = await load_store_context(store_id)
    was_gone = await _off_sale(store_id, product_id)
    async with DsersClient(ctx.call_context()) as api:
        dsers_id = await supplier_links.approve(api, ctx, product_id, supplier_product, links)
        await _save_fresh(api, store_id, product_id, await _dsers_store_id(api, ctx), dsers_id, was_gone=was_gone)


async def choose_supplier(store_id: str, product_id: str, supplier_product: str, *, correlation_id: str = "") -> dict:
    ctx = await load_store_context(store_id, correlation_id=correlation_id)
    was_gone = await _off_sale(store_id, product_id)
    async with DsersClient(ctx.call_context(correlation_id)) as api:
        if dsers_id := await supplier_links.choose_supplier(api, ctx, product_id, supplier_product):
            await _save_fresh(api, store_id, product_id, await _dsers_store_id(api, ctx), dsers_id, was_gone=was_gone)
    return {"product_id": product_id}


async def sync_supplier_stock(
    store_id: str, *, only: str = "", correlation_id: str = "", heartbeat: Callable[[], Awaitable[Any]] | None = None,
) -> dict:
    """Read every product's supplier stock from DSers, and relink options whose supplier only renamed them.

    Shop stock changes only for a product whose supplier is gone (to 0) or has been replaced or come back.
    Products whose supplier has sold out are offered, or moved to, another one.
    `only`: check just this product, and read it in full.
    """
    if not is_connected():
        return {"skipped": "DSers isn't connected"}
    ctx = await load_store_context(store_id, correlation_id=correlation_id)
    products = await product_store.list_products(store_id, statuses=(), limit=1000)
    product_of = {str(variant["id"]): product["product_id"]
                  for product in products
                  for variant in product.get("variants") or []}
    variants_of: dict[str, set[str]] = {}
    for variant_id, product_id in product_of.items():
        variants_of.setdefault(product_id, set()).add(variant_id)
    on_sale = {str(p["product_id"]) for p in products if any(v["available"] for v in p.get("variants") or [])}
    checked: dict[str, int] = {}
    missing: dict[str, list[tuple[str, str]]] = {}
    failed = 0
    unlinked: dict[str, str] = {}   # product → DSers id, for products with an option DSers can't order
    relinked = 0
    async with DsersClient(ctx.call_context(correlation_id)) as api:
        dsers_store = await _dsers_store_id(api, ctx)
        if not dsers_store:
            return {"skipped": "this shop isn't in the connected DSers account"}
        managed = await _managed_products(api, dsers_store)
        before = await stock_store.list_stock(store_id)
        sold_in = {str(p["product_id"]): supplier_links.countries(ctx, p) for p in products}
        by_country: dict[str, dict[tuple[str, str], dict]] = defaultdict(dict)

        async def listings_of(pairs_of: dict[str, list[tuple[str, str]]]) -> dict[str, dict[tuple[str, str], dict]]:
            for country in sorted({c for p in pairs_of for c in sold_in[p]}):
                wanted = {pair for p, pairs in pairs_of.items() if country in sold_in[p] for pair in pairs}
                by_country[country] |= await supplier_links.supplier_products(api, country, wanted - set(by_country[country]))
            return {p: _listings_in([by_country[c] for c in sold_in[p]], pairs) for p, pairs in pairs_of.items()}

        limits = ctx.settings.catalog
        suppliers_of = {str(i["dsers_product_id"]): _supplier_pairs(i) for i in managed}
        in_bulk: dict[str, dict[str, int]] = {}
        waiting: dict[str, str] = {}   # DSers id → product: no supplier stock, looked into lately and unchanged since
        if only:
            managed = [i for i in managed if str(i["dsers_product_id"]) == before.get(only, {}).get("dsers_product_id")]
            if not managed:
                raise NotFoundError("DSers no longer has this product. Run a sync.")
        else:
            in_bulk = await _bulk_quantities(api, managed, before, variants_of, limits.full_read_checks)
            looked_into = {p: row for p, row in before.items()
                           if row["broken_state"] and not row["quantities"] and p in variants_of
                           and row["dsers_product_id"] in suppliers_of
                           and row["links_read_at"] > time.time() - limits.broken_link_recheck_days * 86400}
            seen = await listings_of({p: suppliers_of[row["dsers_product_id"]] for p, row in looked_into.items()})
            waiting = {row["dsers_product_id"]: p for p, row in looked_into.items()
                       if _broken_state(suppliers_of[row["dsers_product_id"]], seen[p], variants_of[p], sold_in[p])
                       in ("", row["broken_state"])}
        for number, item in enumerate(managed):
            if heartbeat and number % 10 == 0:
                await heartbeat()
            links = None   # keep the stored ones
            if (quantities := in_bulk.get(str(item["dsers_product_id"]))) is not None:
                variant_ids = list(quantities)
            elif waits := waiting.get(str(item["dsers_product_id"])):
                quantities, variant_ids = {}, list(variants_of[waits])
            else:
                try:
                    detail = await api.call("get_managed_store_product", {
                        "dsers_store_id": dsers_store, "dsers_product_id": item["dsers_product_id"]})
                except RateLimited:
                    raise
                except ExternalServiceError as exc:
                    failed += 1
                    logger.warning("DSers product %s could not be read: %s", item["dsers_product_id"], exc)
                    continue
                quantities, links = _quantities(detail), _links(item, detail)
                variant_ids = [str(v["sales_product_variant_id"]) for v in detail.get("sales_product_variant_list") or []]
            product_id = next((product_of[v] for v in variant_ids if v in product_of), "")
            # DSers can hold the same shop product twice; the entry with more supplier numbers is the live one.
            if not product_id or checked.get(product_id, -1) >= len(quantities):
                continue
            checked[product_id] = len(quantities)
            missing.pop(product_id, None)
            unlinked.pop(product_id, None)
            if any(v not in quantities for v in variant_ids):
                unlinked[product_id] = str(item["dsers_product_id"])
            if not quantities:
                missing[product_id] = _supplier_pairs(item)
            listing = before.get(product_id, {}).get("listing", "")
            if quantities and (listing != "gone" or await _auto_stock(
                    api, store_id, product_id, {"dsers_store_id": dsers_store, "dsers_product_id": str(item["dsers_product_id"])},
                    "match", "supplier is back")):
                listing = ""
            await stock_store.save_stock(store_id, product_id, str(item["dsers_product_id"]), quantities, links=links,
                                         listing=listing)
        if managed and failed == len(managed):
            raise ExternalServiceError("dsers", "no product could be read from DSers")
        stored = await stock_store.list_stock(store_id)
        for product_id in checked:
            fix = stored[product_id]["fix"]
            if product_id not in unlinked and fix and not (
                    fix.get("sold_out") and 0 in stored[product_id]["quantities"].values()):
                await stock_store.set_fix(store_id, product_id, {})
        listings = await listings_of({p: suppliers_of[d] for p, d in unlinked.items()})
        # an unreadable listing keeps its last state
        states = {p: state for p, pairs in missing.items() if (state := _listing_state(pairs, listings[p]))}
        await stock_store.set_listings(store_id, states)
        for product_id in (p for p, state in states.items() if state == "gone" and p in on_sale):
            await _auto_stock(api, store_id, product_id,   # first, so nobody can buy it while we look for another supplier
                              {"dsers_store_id": dsers_store, "dsers_product_id": stored[product_id]["dsers_product_id"]},
                              "zero", "supplier is gone")
        await _zero_sold_out(api, store_id, dsers_store,
                             [p for p in products if str(p["product_id"]) in checked], stored)
        for product_id, dsers_id in unlinked.items():
            if dsers_id in waiting:
                continue
            if heartbeat:
                await heartbeat()
            try:
                if await supplier_links.repair(api, ctx, product_id, dsers_id, stored[product_id]["fix"], listings[product_id],
                                               sold_in[product_id]):
                    relinked += 1
                    missing.pop(product_id, None)
                    await _save_fresh(api, store_id, product_id, dsers_store, dsers_id,
                                      was_gone=states.get(product_id) == "gone")
                elif product_id in missing:
                    await stock_store.set_broken_state(store_id, product_id, _broken_state(
                        suppliers_of[dsers_id], listings[product_id], variants_of[product_id], sold_in[product_id]))
            except RateLimited:
                raise
            except (ExternalServiceError, ValidationError) as exc:
                logger.warning("DSers product %s could not be relinked: %s", dsers_id, exc)
        active = {str(p["product_id"]) for p in products if p["status"] == "ACTIVE"}
        due = _sold_out_due(before, stored, (active & set(checked)) - set(unlinked), now=int(time.time()),
                            retry_days=ctx.settings.catalog.sold_out_retry_days)
        relinked += await _replace_sold_out(api, ctx, dsers_store, due, stored, sold_in, heartbeat)
    if only:
        await record(store_id, "catalog", only, "Supplier checked in DSers" + (" and relinked" if relinked else ""),
                     stage="catalog.suppliers", correlation_id=correlation_id)
        return {"checked": len(checked), "relinked": relinked}
    await observability.set_state(LAST_CHECK + store_id, int(time.time()))
    if not failed:
        await stock_store.delete_except(store_id, checked)
    problems = sum(1 for view in (await supplier_views(store_id)).values() if view["state"] in PROBLEM_STATES)
    summary = {"checked": len(checked), "failed": failed, "problems": problems, "relinked": relinked}
    await record(store_id, "catalog", store_id,
                 f"Supplier stock checked in DSers: {len(checked)} products, {problems} with a supplier problem"
                 + (f", {relinked} relinked" if relinked else "")
                 + (f", {failed} could not be read" if failed else ""),
                 level="warning" if failed else "info", stage="catalog.suppliers", data=summary,
                 correlation_id=correlation_id)
    return summary


async def set_shop_stock(store_id: str, product_id: str, action: str) -> dict:
    """Set one product's shop stock through DSers: "zero", or "match" what its supplier has right now.

    Matching puts an option with no supplier at 0, because it can't be ordered.
    """
    stock = (await stock_store.list_stock(store_id)).get(product_id)
    if not stock:
        raise NotFoundError("This product hasn't been checked in DSers yet. Run a sync first.")
    ctx = await load_store_context(store_id)
    async with DsersClient(ctx.call_context()) as api:
        dsers_store = await _dsers_store_id(api, ctx)
        ids = {"dsers_store_id": dsers_store, "dsers_product_id": stock["dsers_product_id"]}
        detail = await api.call("get_managed_store_product", ids)
        quantities = _quantities(detail)
        if action == "match" and not quantities:
            raise ValidationError("DSers has no supplier stock for this product now, so there is nothing to match.")
        done = await _set_stock(api, store_id, product_id, ids, detail, action)
    await stock_store.save_stock(store_id, product_id, stock["dsers_product_id"], quantities,
                                 listing="" if quantities else stock["listing"])
    return done
