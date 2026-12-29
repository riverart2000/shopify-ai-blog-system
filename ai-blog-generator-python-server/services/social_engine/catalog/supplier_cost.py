"""Would another supplier cost us about the same? Checked before a product moves to it without asking."""
from __future__ import annotations

import re

from ..context import StoreContext
from ..errors import ExternalServiceError
from ..http import ServiceClient
from .shopify_api import ShopifyCatalogClient


async def exchange_rate(ctx: StoreContext, source: str, target: str) -> float:
    """Today's European Central Bank rate."""
    client = ServiceClient("ecb", "https://www.ecb.europa.eu", timeout=20.0)
    try:
        page = await client.request("GET", "/stats/eurofxref/eurofxref-daily.xml", operation="rates",
                                    ctx=ctx.call_context("supplier_match"))
    finally:
        await client.aclose()
    rates = {"EUR": 1.0, **{c: float(r) for c, r in re.findall(r"currency='([A-Z]{3})' rate='([\d.]+)'", page.text)}}
    if source not in rates or target not in rates:
        raise ExternalServiceError("ecb", f"no exchange rate from {source} to {target}")
    return rates[target] / rates[source]


async def similar_cost(ctx: StoreContext, product_id: str, supplier: dict, detail: dict, links: dict[str, str]) -> bool:
    """Every option costs about what we paid the last supplier, and delivery is a small part of our price."""
    limits = ctx.settings.catalog
    async with ShopifyCatalogClient(ctx.store_config, call_context=ctx.call_context("supplier_match")) as shopify:
        ours = await shopify.variant_costs(product_id)
    prices = {v["supplier_product_variant_id"]: (float(v.get("supplier_product_variant_price_amount") or 0),
                                                 v.get("supplier_product_variant_currency"))
              for v in detail["supplier_product_variant_list"]}
    rates: dict[tuple[str, str], float] = {}
    for our_id, their_id in links.items():
        if our_id not in ours:   # Shopify doesn't know what it cost us
            return False
        price, cost, currency = ours[our_id]
        their_price, their_currency = prices[their_id]
        converted = []
        for amount, source in ((their_price, their_currency), (float(supplier["shipping"]), supplier["shipping_currency"])):
            if (source, currency) not in rates:
                rates[source, currency] = 1.0 if source == currency else await exchange_rate(ctx, source, currency)
            converted.append(amount * rates[source, currency])
        if (abs(converted[0] - cost) > cost * limits.auto_supplier_cost_change_pct / 100
                or converted[1] > price * limits.auto_supplier_shipping_pct / 100):
            return False
    return True
