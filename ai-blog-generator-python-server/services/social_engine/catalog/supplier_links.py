"""Repair DSers links between our options and a supplier's, after the supplier renamed, removed or replaced them.

A wrong link sends a customer the wrong item, so only an unmistakable match is linked without asking, and only when
every broken option of the product has one (otherwise the listing may have become another product). Everything else
becomes a `fix` the owner approves on the Products page, with the local model's suggestion filled in.

shortcut: DSers' Basic mapping only; the few Advanced products are still relinked by hand in DSers.
"""
from __future__ import annotations

import logging
import re
from itertools import permutations
from typing import Any

from pydantic import BaseModel, Field

from db.social_engine import products as product_store
from db.social_engine import supplier_stock as stock_store

from ..activity import record
from ..ai import prompts
from ..ai.base import LLMRequest
from ..ai.llm import get_router
from ..context import StoreContext
from ..errors import (ExternalServiceError, NotFoundError, RateLimited, SocialEngineError, ValidationError,
                      describe)
from .dsers import DsersClient
from .supplier_cost import similar_cost

logger = logging.getLogger("ai_blog_server.social_engine.suppliers")

MAX_PHOTOS = 12      # more than this and the model compares names only
SUPPLIERS_SHOWN = 5   # the model looks at all of them
_NOT = frozenset({"no", "not", "non", "without"})


def _words(name: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", name.lower()))


def _same_name(ours: str, theirs: str, all_theirs: list[str]) -> bool:
    """Equal, or theirs only adds words ("Lotus bowl" → "Lotus singing bowl") and no other option could be meant."""
    a, b = _words(ours), _words(theirs)
    if not a or not a <= b:
        return False
    if a == b:
        return True
    added = b - a
    if added & _NOT or any(ch.isdigit() for word in added for ch in word):
        return False
    return sum(a <= _words(name) for name in all_theirs) == 1


def broken_options(mapping: dict) -> list[dict]:
    """Our options DSers can't order any more."""
    if mapping.get("mapping_type") != "Basic":
        return []
    return [row for row in mapping.get("mapping") or [] if not row.get("mappings")]


def _supplier_of(mapping: dict) -> tuple[str, str, bool]:
    """(platform, supplier product, is it the only one)."""
    found = [(m["supplier_platform_id"], m["supplier_product_id"]) for row in mapping.get("mapping") or []
             for m in row.get("mappings") or [] if m.get("is_default")]
    found += [(m["supplier_platform_id"], m["supplier_product_id"]) for m in mapping.get("basic_option_maps") or []]
    unique = list(dict.fromkeys(found))
    return (*unique[0], len(unique) == 1) if unique else ("", "", False)


def _variant_options(detail: dict, variant: dict) -> list[dict]:
    """The supplier variant's option and value ids; DSers lists its value names in the order of the options."""
    out = []
    options = detail.get("supplier_product_option_list") or []
    names = variant.get("supplier_product_variant_options") or []
    if len(options) != len(names):
        raise ValidationError("DSers' answer about this supplier's options is incomplete.")
    for option, name in zip(options, names):
        ids = [v["supplier_product_option_value_id"] for v in option["supplier_product_option_value_list"]
               if v["supplier_product_option_value_name"] == name]
        if len(ids) != 1:
            raise ValidationError(f"The supplier has {len(ids)} options called '{name}'.")
        out.append({"option_id": option["supplier_product_option_id"], "option_value_id": ids[0]})
    return out


def clear_matches(mapping: dict, detail: dict) -> dict[str, str] | None:
    """{our option: supplier option} when every broken option has exactly one possible answer, else None."""
    _, supplier_product, only_one = _supplier_of(mapping)
    broken = broken_options(mapping)
    if not only_one or not broken:
        return None
    pairs = {(p["sales_option_id"], p["sales_option_value_id"]): (p["supplier_option_id"], p["supplier_option_value_id"])
             for m in mapping.get("basic_option_maps") or [] if m["supplier_product_id"] == supplier_product
             for p in m.get("option_pairs") or []}
    theirs = {o["supplier_product_option_id"]: {v["supplier_product_option_value_id"]: v["supplier_product_option_value_name"]
                                                for v in o["supplier_product_option_value_list"]}
              for o in detail.get("supplier_product_option_list") or []}
    our_values: dict[str, set[str]] = {}
    for row in mapping["mapping"]:
        for option in row["sales_product_variant_options"]:
            our_values.setdefault(option["option_id"], set()).add(option["option_value_id"])

    links: dict[str, str] = {}
    for row in broken:
        wanted: dict[str, str] = {}
        for option in row["sales_product_variant_options"]:
            option_id, value_id = pairs.get((option["option_id"], option["option_value_id"]), ("", ""))
            if option_id not in theirs:
                if len(our_values[option["option_id"]]) > 1:
                    return None   # customers choose between values the supplier no longer offers
                continue
            values = theirs[option_id]
            if value_id not in values or not _same_name(option["option_value_name"], values[value_id], list(values.values())):
                return None
            wanted[option_id] = value_id
        if not wanted:
            return None
        for option_id, values in theirs.items():
            if option_id not in wanted:
                if len(values) != 1:
                    return None   # the supplier added a choice we never offered
                wanted[option_id] = next(iter(values))
        try:
            fits = [v["supplier_product_variant_id"] for v in detail.get("supplier_product_variant_list") or []
                    if {o["option_id"]: o["option_value_id"] for o in _variant_options(detail, v)} == wanted]
        except ValidationError:
            return None
        if len(fits) != 1:
            return None
        links[row["sales_product_variant_id"]] = fits[0]
    return links if len(set(links.values())) == len(links) else None


async def _mapping(api: DsersClient, dsers_product_id: str) -> dict:
    return await api.call("get_store_product_mapping", {"dsers_product_id": dsers_product_id})


async def supplier_products(api: DsersClient, country: str, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """{(platform, listing): its details, {} when it no longer exists}, ten a request. Unreadable ones are left out."""
    found: dict[tuple[str, str], dict] = {}
    for platform in sorted({p for p, _ in pairs}):
        ids = sorted(listing for p, listing in pairs if p == platform)
        for start in range(0, len(ids), 10):
            answer = await api.call("batch_get_supplier_products", {
                "supplier_platform_id": platform, "country": country,
                "items": [{"request_id": i, "supplier_product_id": i} for i in ids[start:start + 10]]})
            for item in answer.get("items") or []:
                if item.get("status") in ("success", "not_found"):
                    found[(platform, item["request_id"])] = item.get("detail") or {}
    return found


def countries(ctx: StoreContext, product: dict | None) -> list[str]:
    """Where the product is sold, so where its supplier must deliver."""
    return (product or {}).get("markets") or [ctx.settings.catalog.supplier_country]


async def _supplier_product(api: DsersClient, country: str, platform: str, product: str) -> dict:
    found = await supplier_products(api, country, {(platform, product)})
    if (platform, product) not in found:
        raise ExternalServiceError("dsers", f"supplier product {product} could not be read")
    return found[(platform, product)]


def option_pairs(mapping: dict, detail: dict, links: dict[str, str], *, replace: bool) -> list[dict]:
    """Which supplier option value each of our option values stands for. DSers saves no link without these.

    Options that still work keep their pairs, so the new ones have to agree with them.
    """
    variants = {v["supplier_product_variant_id"]: v for v in detail["supplier_product_variant_list"]}
    rows: list[tuple[dict[str, str], dict[str, str]]] = []
    for row in mapping["mapping"]:
        theirs = links.get(row["sales_product_variant_id"])
        if theirs:
            options = _variant_options(detail, variants[theirs])
        elif replace or not row.get("mappings"):
            continue
        else:
            options = next((m["supplier_product_variant_options"] for m in row["mappings"] if m.get("is_default")), [])
        rows.append(({o["option_id"]: o["option_value_id"] for o in row["sales_product_variant_options"]},
                     {o["option_id"]: o["option_value_id"] for o in options}))
    ours, theirs_ids = list(rows[0][0]), [o["supplier_product_option_id"] for o in detail["supplier_product_option_list"]]
    before = {p["sales_option_id"]: p["supplier_option_id"] for m in mapping.get("basic_option_maps") or []
              for p in m.get("option_pairs") or []}

    def pairs_for(chosen: tuple[str, ...]) -> dict[tuple[str, str], tuple[str, str]] | None:
        found: dict[tuple[str, str], tuple[str, str]] = {}
        for mine, supplier in rows:
            for our_id, their_id in zip(ours, chosen):
                pair = (their_id, supplier.get(their_id, ""))
                if not pair[1] or found.setdefault((our_id, mine[our_id]), pair) != pair:
                    return None
        fixed = set(theirs_ids) - set(chosen)
        return found if all(len({supplier.get(i) for _, supplier in rows}) == 1 for i in fixed) else None

    # options that belonged together before come first
    for chosen in sorted(permutations(theirs_ids, len(ours)),
                         key=lambda c: -sum(before.get(a) == b for a, b in zip(ours, c))):
        if found := pairs_for(chosen):
            return [{"sales_option_id": a, "sales_option_value_id": b, "supplier_option_id": c, "supplier_option_value_id": d}
                    for (a, b), (c, d) in found.items()]
    raise ValidationError("DSers can't save this link here, because the supplier's choices don't line up with yours "
                          "(for example, one of your choices no longer exists there). Relink it by hand in DSers.")


async def write_links(api: DsersClient, dsers_product_id: str, mapping: dict, platform: str, supplier_product: str,
                      detail: dict, links: dict[str, str], *, replace: bool = False) -> None:
    """Save the links and read them back. `replace` moves the whole product to this supplier."""
    variants = {v["supplier_product_variant_id"]: v for v in detail.get("supplier_product_variant_list") or []}
    ours = {row["sales_product_variant_id"] for row in mapping.get("mapping") or []}
    if not links or not set(links) <= ours or not set(links.values()) <= set(variants):
        raise ValidationError("The options have changed since this was suggested. Sync again.")
    changes: list[dict[str, Any]] = [{"sales_product_variant_id": ours_id, "mappings": [{
        "is_default": True, "supplier_platform_id": platform, "supplier_product_id": supplier_product,
        "supplier_product_title": detail.get("supplier_product_title") or "",
        "supplier_product_main_image_url": detail.get("supplier_product_main_image_url") or "",
        "supplier_product_quantity": 1, "supplier_product_variant_id": theirs_id,
        "supplier_product_variant_name": variants[theirs_id].get("supplier_product_variant_name") or "",
        "supplier_product_variant_options": _variant_options(detail, variants[theirs_id]),
    }]} for ours_id, theirs_id in links.items()]
    if replace:   # Basic mapping allows one main supplier, so no option may stay with the old one
        changes += [{"sales_product_variant_id": ours_id, "mappings": []} for ours_id in sorted(ours - set(links))]
    await api.call("apply_product_mapping", {
        "dsers_product_id": dsers_product_id, "mapping_type": "Basic", "mapping": changes,
        "basic_option_maps": [{"supplier_platform_id": platform, "supplier_product_id": supplier_product,
                               "option_pairs": option_pairs(mapping, detail, links, replace=replace)}]}, writes=True)
    saved = {row["sales_product_variant_id"]: {m["supplier_product_variant_id"] for m in row.get("mappings") or []
                                               if m["supplier_product_id"] == supplier_product}
             for row in (await _mapping(api, dsers_product_id)).get("mapping") or []}
    if any(theirs_id not in saved.get(ours_id, set()) for ours_id, theirs_id in links.items()):
        raise ExternalServiceError("dsers", "DSers didn't keep the new supplier link. Check the product in DSers.",
                                   status_code=None)


class _SameProduct(BaseModel):
    same_product: bool
    difference: str = Field("", max_length=300)


class _Match(BaseModel):
    option: int
    supplier_option: int = 0
    reason: str = Field("", max_length=300)


class _Matches(BaseModel):
    matches: list[_Match]


async def _photos(ctx: StoreContext, urls: list[str]) -> list[str]:
    """Local copies for the vision model, or none at all: photos the prompt counts must all be there."""
    from ..creatives.images import ImageFetcher, cache_file, sized_url

    ai = ctx.settings.ai
    if ai.vision_model != ai.model or not all(urls) or len(urls) > MAX_PHOTOS:
        return []
    try:
        async with ImageFetcher(store_id=ctx.store_id, correlation_id="supplier_match") as fetcher:
            for url in urls:
                await fetcher.fetch_bytes(url)
            return [str(cache_file(sized_url(url, fetcher.width))) for url in urls]
    except Exception as exc:
        logger.info("Supplier photos skipped: %s", describe(exc)[1], extra={"store_id": ctx.store_id})
        return []


async def _suggest(ctx: StoreContext, title: str, rows: list[dict], detail: dict, *, photos_only: bool = False,
                   ) -> dict[str, tuple[str, str]]:
    """The local model's guess per option: {our option: (supplier option or "", why)}. Empty when it can't help."""
    variants = detail["supplier_product_variant_list"]
    images = await _photos(ctx, [r.get("sales_product_variant_image_url") or "" for r in rows]
                           + [v.get("supplier_product_variant_image_url") or "" for v in variants])
    if photos_only and not images:   # "A" and "B" say nothing without their photos
        return {}

    def check(answer: _Matches) -> None:
        if any(not 1 <= m.option <= len(rows) or not 0 <= m.supplier_option <= len(variants) for m in answer.matches):
            raise ValueError("Use only the option numbers from the two lists.")

    try:
        answer, _ = await get_router(ctx).structured(
            "supplier_match", LLMRequest(
                prompt=prompts.supplier_match_prompt(
                    title, [r["sales_product_variant_name"] for r in rows],
                    detail.get("supplier_product_title") or "",
                    [v["supplier_product_variant_name"] for v in variants], photos=bool(images)),
                images=images, temperature=0),
            _Matches, ctx=ctx.call_context("supplier_match"), postprocess=check)
    except Exception as exc:   # the owner can still choose without a suggestion
        logger.warning("No supplier suggestion for %s: %s", title, describe(exc)[1], extra={"store_id": ctx.store_id})
        return {}
    return {rows[m.option - 1]["sales_product_variant_id"]:
            (variants[m.supplier_option - 1]["supplier_product_variant_id"] if m.supplier_option else "", m.reason)
            for m in answer.matches}


async def _options_fix(ctx: StoreContext, mapping: dict, rows: list[dict], platform: str, supplier_product: str,
                       detail: dict, *, replace: bool, old: dict) -> dict:
    fix = {
        "kind": "options", "replace": replace,
        "supplier": {"platform_id": platform, "product_id": supplier_product,
                     "title": detail.get("supplier_product_title") or "", "url": detail.get("supplier_product_url") or ""},
        "choices": [{"id": v["supplier_product_variant_id"], "title": v["supplier_product_variant_name"],
                     "stock": v.get("supplier_product_variant_inventory_quantity"),
                     "price": v.get("supplier_product_variant_price_amount") or "",
                     "currency": v.get("supplier_product_variant_currency") or ""}
                    for v in detail["supplier_product_variant_list"]],
    }

    def asked(f: dict) -> tuple:
        return (f.get("supplier", {}).get("product_id"), [(c["id"], c["title"]) for c in f.get("choices") or []])

    known = {o["id"]: o for o in old.get("options") or []} if asked(old) == asked(fix) else {}
    ids = [r["sales_product_variant_id"] for r in rows]
    if set(ids) <= set(known) and any(known[i]["reason"] for i in ids):
        fix["options"] = [known[i] for i in ids]   # nothing changed since the model last looked
        return fix
    guesses = await _suggest(ctx, mapping.get("sales_product_title") or "", rows, detail)
    fix["options"] = [{"id": r["sales_product_variant_id"], "title": r["sales_product_variant_name"],
                       "suggested": guesses.get(r["sales_product_variant_id"], ("", ""))[0],
                       "reason": guesses.get(r["sales_product_variant_id"], ("", ""))[1]} for r in rows]
    return fix


def _delivery(ctx: StoreContext, quotes: list[dict], country: str) -> tuple[dict, bool]:
    """The cheapest quote that is fast enough, else the cheapest; and whether it is fast enough."""
    limits = ctx.settings.catalog

    def fast(quote: dict) -> bool:
        origin = "GB" if quote["ship_from"] == "UK" else quote["ship_from"]
        return quote["max_days"] <= (limits.auto_supplier_local_days if origin == country else limits.auto_supplier_abroad_days)

    best = min(quotes, key=lambda q: (not fast(q), float(q["amount"])))
    return best, fast(best)


async def _suppliers_fix(api: DsersClient, ctx: StoreContext, dsers_product_id: str, sold_in: list[str]) -> dict:
    """The supplier's listing is gone: who else sells this and delivers everywhere we sell it, the fast ones first."""
    found: dict[str, dict] = {}
    routes: dict[str, list[tuple[str, dict, bool]]] = {}
    for country in sold_in:
        answer = await api.call("search_ai_mapping_candidates", {"dsers_product_id": dsers_product_id, "ship_to": country})
        for c in answer.get("candidates") or []:
            quotes = c.get("supplier_product_freight_quotes") or []
            if quotes and c.get("supplier_product_inventory_quantity"):
                found.setdefault(c["supplier_product_id"], c)
                routes.setdefault(c["supplier_product_id"], []).append((country, *_delivery(ctx, quotes, country)))
    suppliers = []
    for product, c in found.items():
        if len(routes[product]) < len(sold_in):
            continue
        dearest = max((quote for _, quote, _ in routes[product]), key=lambda q: float(q["amount"]))
        suppliers.append({
            "platform_id": c["supplier_platform_id"], "product_id": product,
            "title": c["supplier_product_title"], "image": c.get("supplier_product_main_image_url") or "",
            "url": (f"https://www.aliexpress.com/item/{product}.html"
                    if c.get("supplier_platform_name") == "AliExpress" else ""),
            "price": c.get("supplier_product_min_price_amount") or "", "price_max": c.get("supplier_product_max_price_amount") or "",
            "currency": c.get("supplier_product_currency") or "", "stock": c["supplier_product_inventory_quantity"],
            "shipping": dearest["amount"], "shipping_currency": dearest["currency"],
            "fast": all(fast for _, _, fast in routes[product]),
            "delivery": "; ".join(f"to {country}: {q['amount']} {q['currency']}, {q['min_days']}–{q['max_days']} days from {q['ship_from']}"
                                  for country, q, _ in routes[product]),
        })
    return {"kind": "supplier", "suppliers": sorted(suppliers, key=lambda s: not s["fast"])}


async def _judge(ctx: StoreContext, title: str, photo: str, supplier: dict) -> None:
    """The local model compares main photos and notes on the supplier whether it is our product, once per listing."""
    if "same" in supplier or not (images := await _photos(ctx, [photo, supplier["image"]])):
        return
    try:
        answer, _ = await get_router(ctx).structured(
            "supplier_match", LLMRequest(prompt=prompts.same_product_prompt(title, supplier["title"]),
                                         images=images, temperature=0),
            _SameProduct, ctx=ctx.call_context("supplier_match"))
    except Exception as exc:   # the owner can still choose
        logger.warning("Supplier photo not compared for %s: %s", title, describe(exc)[1], extra={"store_id": ctx.store_id})
        return
    supplier |= {"same": answer.same_product, "difference": "" if answer.same_product else answer.difference}


def shown_fix(fix: dict) -> dict:
    """The fix as the page lists it: the few best suppliers. The owner's pick first, then fast ones, then the same product."""
    if not fix.get("suppliers"):
        return fix
    picked = (fix.get("supplier") or {}).get("product_id")
    ranked = sorted(fix["suppliers"], key=lambda s: (s["product_id"] != picked, not s.get("fast"), not s.get("same")))
    return {**fix, "suppliers": ranked[:SUPPLIERS_SHOWN]}


async def _move_if_same(api: DsersClient, ctx: StoreContext, product_id: str, dsers_product_id: str, mapping: dict,
                        suppliers: list[dict], sold_in: list[str], *, min_stock: int = 0) -> bool:
    """Move the product to the first fast supplier that sells the same item at a similar cost, with `min_stock` of
    every option. False: ask the owner."""
    title, rows = mapping.get("sales_product_title") or "", mapping["mapping"]
    for supplier in suppliers:
        if not supplier.get("fast"):
            continue
        await _judge(ctx, title, mapping.get("sales_product_main_image_url") or "", supplier)
        if not supplier.get("same"):
            continue
        try:
            detail = await _supplier_product(api, sold_in[0], supplier["platform_id"], supplier["product_id"])
            if detail.get("supplier_product_listing_status") != "OnSelling" or not detail.get("supplier_product_variant_list"):
                continue
            guesses = await _suggest(ctx, title, rows, detail, photos_only=True)
            links = {option: theirs for option, (theirs, _) in guesses.items() if theirs}
            stock = {v["supplier_product_variant_id"]: v.get("supplier_product_variant_inventory_quantity") or 0
                     for v in detail["supplier_product_variant_list"]}
            if (len(links) != len(rows) or len(set(links.values())) != len(rows)
                    or min(stock[theirs] for theirs in links.values()) < min_stock
                    or not await similar_cost(ctx, product_id, supplier, detail, links)):
                continue
        except RateLimited:
            raise
        except SocialEngineError as exc:
            logger.warning("Supplier %s could not be compared: %s", supplier["product_id"], exc, extra={"store_id": ctx.store_id})
            continue
        await write_links(api, dsers_product_id, mapping, supplier["platform_id"], supplier["product_id"], detail, links,
                          replace=True)
        await stock_store.set_fix(ctx.store_id, product_id, {})
        await _log(ctx, product_id, mapping, detail, links,
                   f"automatically with a new supplier ({supplier['url'] or supplier['title']})")
        return True
    return False


async def repair(api: DsersClient, ctx: StoreContext, product_id: str, dsers_product_id: str, old: dict,
                 listings: dict[tuple[str, str], dict], sold_in: list[str]) -> bool:
    """Link a product's clear matches (True), or keep a fix for the owner to approve (False)."""
    mapping = await _mapping(api, dsers_product_id)
    broken = broken_options(mapping)
    platform, supplier_product, _ = _supplier_of(mapping)
    if not broken or not supplier_product:
        await stock_store.set_fix(ctx.store_id, product_id, {})
        return False
    if old.get("replace"):   # the owner already picked another supplier: keep that choice, with fresh options
        picked = old["supplier"]
        detail = await _supplier_product(api, sold_in[0], picked["platform_id"], picked["product_id"])
        if detail.get("supplier_product_listing_status") == "OnSelling" and detail.get("supplier_product_variant_list"):
            fix = await _options_fix(ctx, mapping, mapping["mapping"], picked["platform_id"], picked["product_id"], detail,
                                     replace=True, old=old)
            await stock_store.set_fix(ctx.store_id, product_id, {**fix, "suppliers": old["suppliers"]})
            return False
    detail = listings.get((platform, supplier_product))
    if detail is None:
        detail = await _supplier_product(api, sold_in[0], platform, supplier_product)
    if detail.get("supplier_product_listing_status") != "OnSelling" or not detail.get("supplier_product_variant_list"):
        fix = await _suppliers_fix(api, ctx, dsers_product_id, sold_in)
        judged = {s["product_id"]: s for s in old.get("suppliers") or [] if "same" in s}
        for supplier in fix["suppliers"]:
            if (known := judged.get(supplier["product_id"])) and known["image"] == supplier["image"]:
                supplier |= {"same": known["same"], "difference": known["difference"]}
        await stock_store.set_fix(ctx.store_id, product_id, fix)   # still offered if DSers refuses the link
        if await _move_if_same(api, ctx, product_id, dsers_product_id, mapping, fix["suppliers"], sold_in):
            return True
    elif links := clear_matches(mapping, detail):
        await write_links(api, dsers_product_id, mapping, platform, supplier_product, detail, links)
        await stock_store.set_fix(ctx.store_id, product_id, {})
        await _log(ctx, product_id, mapping, detail, links, "automatically")
        return True
    else:
        fix = await _options_fix(ctx, mapping, broken, platform, supplier_product, detail, replace=False, old=old)
    await stock_store.set_fix(ctx.store_id, product_id, fix)
    return False


async def replace_sold_out(api: DsersClient, ctx: StoreContext, product_id: str, dsers_product_id: str,
                           sold_in: list[str]) -> bool:
    """The supplier still lists the product but has run out: move to another (True), or offer the ones found (False)."""
    mapping = await _mapping(api, dsers_product_id)
    _, current, only = _supplier_of(mapping)
    if mapping.get("mapping_type") != "Basic" or not only:
        return False
    fix = await _suppliers_fix(api, ctx, dsers_product_id, sold_in)
    # its other options may still be in stock, so DSers can offer the same listing back
    fix = {**fix, "sold_out": True, "suppliers": [s for s in fix["suppliers"] if s["product_id"] != current]}
    if not fix["suppliers"]:
        await stock_store.set_fix(ctx.store_id, product_id, {})
        return False
    await stock_store.set_fix(ctx.store_id, product_id, fix)   # still offered if DSers refuses the link
    if await _move_if_same(api, ctx, product_id, dsers_product_id, mapping, fix["suppliers"], sold_in,
                           min_stock=ctx.settings.catalog.sold_out_min_stock):
        return True
    await stock_store.set_fix(ctx.store_id, product_id, fix)   # now with what the model saw
    return False


async def _log(ctx: StoreContext, product_id: str, mapping: dict, detail: dict, links: dict[str, str], how: str) -> None:
    ours = {r["sales_product_variant_id"]: r["sales_product_variant_name"] for r in mapping["mapping"]}
    theirs = {v["supplier_product_variant_id"]: v["supplier_product_variant_name"]
              for v in detail["supplier_product_variant_list"]}
    named = [f"{ours[a]} → {theirs[b]}" for a, b in links.items()]
    await record(ctx.store_id, "catalog", product_id,
                 f"Supplier link fixed {how}: {mapping.get('sales_product_title')} ({', '.join(named[:5])})",
                 stage="catalog.supplier_links", data={"links": links})


async def _stored(store_id: str, product_id: str) -> dict:
    stock = (await stock_store.list_stock(store_id)).get(product_id)
    if not stock or not stock["fix"]:
        raise NotFoundError("There is no supplier link to fix for this product now. Sync again.")
    return stock


async def choose_supplier(api: DsersClient, ctx: StoreContext, product_id: str, supplier_product: str) -> str:
    """The owner picked a replacement supplier. The same item at a similar cost is linked at once, and its DSers id
    returned; otherwise its options are lined up for approval, nothing changes in DSers, and "" is returned."""
    stock = await _stored(ctx.store_id, product_id)
    picked = next((s for s in stock["fix"].get("suppliers") or [] if s["product_id"] == supplier_product), None)
    if not picked:
        raise ValidationError("That supplier is no longer in the list. Sync again.")
    mapping = await _mapping(api, stock["dsers_product_id"])
    sold_in = countries(ctx, await product_store.get_product(ctx.store_id, product_id))
    sold_out = bool(stock["fix"].get("sold_out"))
    if await _move_if_same(api, ctx, product_id, stock["dsers_product_id"], mapping, [picked], sold_in,
                           min_stock=ctx.settings.catalog.sold_out_min_stock if sold_out else 0):
        return stock["dsers_product_id"]
    detail = await _supplier_product(api, sold_in[0], picked["platform_id"], supplier_product)
    if detail.get("supplier_product_listing_status") != "OnSelling" or not detail.get("supplier_product_variant_list"):
        raise ValidationError("That supplier has stopped selling this. Choose another.")
    fix = await _options_fix(ctx, mapping, mapping["mapping"], picked["platform_id"], supplier_product, detail,
                             replace=True, old={})
    await stock_store.set_fix(ctx.store_id, product_id, {**fix, "suppliers": stock["fix"]["suppliers"],
                                                         "sold_out": sold_out})
    return ""


async def approve(api: DsersClient, ctx: StoreContext, product_id: str, supplier_product: str,
                  links: dict[str, str]) -> str:
    """Save the links the owner approved, after checking them against DSers as it is now. Returns the DSers id."""
    stock = await _stored(ctx.store_id, product_id)
    fix = stock["fix"]
    if fix.get("kind") != "options" or fix["supplier"]["product_id"] != supplier_product:
        raise ValidationError("This suggestion has changed. Reload the page and check it again.")
    shown = {c["id"]: c["title"] for c in fix["choices"]}
    platform = fix["supplier"]["platform_id"]
    mapping = await _mapping(api, stock["dsers_product_id"])
    sold_in = countries(ctx, await product_store.get_product(ctx.store_id, product_id))
    detail = await _supplier_product(api, sold_in[0], platform, supplier_product)
    now = {v["supplier_product_variant_id"]: v["supplier_product_variant_name"]
           for v in detail.get("supplier_product_variant_list") or []}
    if not links or not set(links) <= {o["id"] for o in fix["options"]} or any(
            theirs not in shown or now.get(theirs) != shown[theirs] for theirs in links.values()):
        raise ValidationError("The options have changed since this was suggested. Sync again.")
    await write_links(api, stock["dsers_product_id"], mapping, platform, supplier_product, detail, links,
                      replace=fix["replace"])
    await stock_store.set_fix(ctx.store_id, product_id, {})
    await _log(ctx, product_id, mapping, detail, links, "by the owner")
    return stock["dsers_product_id"]
