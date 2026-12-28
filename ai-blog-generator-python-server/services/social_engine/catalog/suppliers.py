"""What suppliers really have, read from DSers, next to what the shop says it has."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from db.social_engine import products as product_store
from db.social_engine import supplier_stock as stock_store

from ..activity import record
from ..context import StoreContext, load_store_context
from ..errors import ExternalServiceError, NotFoundError, RateLimited, ValidationError
from . import supplier_links
from .dsers import DsersClient, is_connected

logger = logging.getLogger("ai_blog_server.social_engine.suppliers")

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
        "options": options, "listing": stock["listing"], "fix": stock["fix"] or None, "checked_at": stock["checked_at"],
        "can_match": bool(quantities) and any(o["shop"] != (o["supplier"] or 0) for o in options),
        "can_zero": any(v["available"] for v in product.get("variants") or []),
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


async def _listings(api: DsersClient, suppliers: dict[str, list[tuple[str, str]]], country: str) -> dict[str, str]:
    """For products with no supplier number: is the listing still selling to our country ("relink") or gone?

    DSers also loses the number when a product is set to price for a country the supplier doesn't ship to.
    """
    out: dict[str, str] = {}
    by_platform: dict[str, set[str]] = {}
    for pairs in suppliers.values():
        for platform, listing in pairs:
            by_platform.setdefault(platform, set()).add(listing)
    status: dict[tuple[str, str], str] = {}
    for platform, listing_ids in by_platform.items():
        ids = sorted(listing_ids)
        for start in range(0, len(ids), 10):
            answer = await api.call("batch_get_supplier_products", {
                "supplier_platform_id": platform, "country": country,
                "items": [{"request_id": i, "supplier_product_id": i} for i in ids[start:start + 10]]})
            for item in answer.get("items") or []:
                selling = (item.get("detail") or {}).get("supplier_product_listing_status") == "OnSelling"
                if item.get("status") in ("success", "not_found"):
                    status[(platform, item["request_id"])] = "relink" if selling else "gone"
    for product_id, pairs in suppliers.items():
        found = {status.get(pair, "") for pair in pairs}
        out[product_id] = "relink" if "relink" in found else "gone" if found == {"gone"} else ""
    return out


async def _save_fresh(api: DsersClient, store_id: str, product_id: str, dsers_store: str, dsers_id: str) -> None:
    detail = await api.call("get_managed_store_product", {"dsers_store_id": dsers_store, "dsers_product_id": dsers_id})
    await stock_store.save_stock(store_id, product_id, dsers_id, _quantities(detail))


async def approve_links(store_id: str, product_id: str, supplier_product: str, links: dict[str, str]) -> None:
    ctx = await load_store_context(store_id)
    async with DsersClient(ctx.call_context()) as api:
        dsers_id = await supplier_links.approve(api, ctx, product_id, supplier_product, links)
        await _save_fresh(api, store_id, product_id, await _dsers_store_id(api, ctx), dsers_id)


async def choose_supplier(store_id: str, product_id: str, supplier_product: str, *, correlation_id: str = "") -> dict:
    ctx = await load_store_context(store_id, correlation_id=correlation_id)
    async with DsersClient(ctx.call_context(correlation_id)) as api:
        await supplier_links.choose_supplier(api, ctx, product_id, supplier_product)
    return {"product_id": product_id}


async def sync_supplier_stock(
    store_id: str, *, correlation_id: str = "", heartbeat: Callable[[], Awaitable[Any]] | None = None,
) -> dict:
    """Read every product's supplier stock from DSers, and relink options whose supplier only renamed them.

    Changes no shop stock itself.
    """
    if not is_connected():
        return {"skipped": "DSers isn't connected"}
    ctx = await load_store_context(store_id, correlation_id=correlation_id)
    product_of = {str(variant["id"]): product["product_id"]
                  for product in await product_store.list_products(store_id, statuses=(), limit=1000)
                  for variant in product.get("variants") or []}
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
        for number, item in enumerate(managed):
            if heartbeat and number % 10 == 0:
                await heartbeat()
            try:
                detail = await api.call("get_managed_store_product", {
                    "dsers_store_id": dsers_store, "dsers_product_id": item["dsers_product_id"]})
            except RateLimited:
                raise
            except ExternalServiceError as exc:
                failed += 1
                logger.warning("DSers product %s could not be read: %s", item["dsers_product_id"], exc)
                continue
            product_id = next((product_of[str(v["sales_product_variant_id"])]
                               for v in detail.get("sales_product_variant_list") or []
                               if str(v["sales_product_variant_id"]) in product_of), "")
            quantities = _quantities(detail)
            # DSers can hold the same shop product twice; the entry with more supplier numbers is the live one.
            if not product_id or checked.get(product_id, -1) >= len(quantities):
                continue
            checked[product_id] = len(quantities)
            missing.pop(product_id, None)
            unlinked.pop(product_id, None)
            if any(str(v["sales_product_variant_id"]) not in quantities for v in detail["sales_product_variant_list"]):
                unlinked[product_id] = str(item["dsers_product_id"])
            if not quantities:
                missing[product_id] = [(str(s["supplier_platform_id"]), str(s["supplier_product_id"]))
                                       for s in item.get("mapped_supplier_product_list") or []]
            await stock_store.save_stock(store_id, product_id, str(item["dsers_product_id"]), quantities)
        if managed and failed == len(managed):
            raise ExternalServiceError("dsers", "no product could be read from DSers")
        stored = await stock_store.list_stock(store_id)
        for product_id in checked:
            if product_id not in unlinked and stored[product_id]["fix"]:
                await stock_store.set_fix(store_id, product_id, {})
        for product_id, dsers_id in unlinked.items():
            if heartbeat:
                await heartbeat()
            try:
                if await supplier_links.repair(api, ctx, product_id, dsers_id, stored[product_id]["fix"]):
                    relinked += 1
                    missing.pop(product_id, None)
                    await _save_fresh(api, store_id, product_id, dsers_store, dsers_id)
            except RateLimited:
                raise
            except (ExternalServiceError, ValidationError) as exc:
                logger.warning("DSers product %s could not be relinked: %s", dsers_id, exc)
        listings = await _listings(api, missing, ctx.settings.catalog.supplier_country)
        await stock_store.set_listings(store_id, listings)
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
        updates = [{"sales_product_variant_id": str(v["sales_product_variant_id"]),
                    "sales_product_variant_inventory_quantity":
                        quantities.get(str(v["sales_product_variant_id"]), 0) if action == "match" else 0}
                   for v in detail["sales_product_variant_list"]]
        for start in range(0, len(updates), 100):
            batch = updates[start:start + 100]
            done = await api.call("update_managed_store_product", {
                **ids, "stock_updates": batch, "stock_auto_sync_action": "keep"}, writes=True)
            if done.get("stock_variants_updated") != len(batch):
                raise ExternalServiceError(
                    "dsers", f"DSers changed {done.get('stock_variants_updated')} of {len(batch)} options. "
                    "Check the product in Shopify.", status_code=None)
    await stock_store.save_stock(store_id, product_id, stock["dsers_product_id"], quantities,
                                 listing="" if quantities else stock["listing"])
    total = sum(u["sales_product_variant_inventory_quantity"] for u in updates)
    await record(store_id, "catalog", product_id, f"Shop stock set to {total} ({action}) through DSers",
                 stage="catalog.suppliers", data={"action": action, "updates": updates})
    return {"options": len(updates), "total": total}
