"""Event sync: Joe's upcoming shows on one page (the source, usually OpenComedy) compared with his other event pages.

Code reads the source and every page it can read without a login, and adds missing dates to the shop's ticket product
through the Shopify Admin API. Only what is left goes to the agent (task_agent.tasks.sync). Nothing is ever deleted,
and prices are never copied: they differ between the sites on purpose or not, which is Joe's call.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from task_agent.config import ROOT

_LD = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S)
LD_JS = """() => [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.outerHTML).join('')"""


class EventSyncError(RuntimeError):
    """The sync can't go on. The message says why, for Joe."""


class Site(BaseModel):
    name: str
    kind: Literal["browser", "eventbrite", "luma", "meetup", "shop"]  # browser: only readable when logged in
    url: str


class Shop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    domain: str
    database: str  # the server database with the store's Shopify login, relative to task-agent/
    store_id: str
    api_version: str
    tickets_per_show: int = Field(ge=1)


class SyncConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: str
    timezone: str
    events_from: str = Field(pattern=r"^https://")  # what the template's two boxes start with
    sync_to: list[str] = Field(min_length=1)
    monthly_limits: dict[Literal["eventbrite", "luma", "meetup"], int] = {}  # shows a month Joe's plan there allows
    shop: Shop


class Show(BaseModel):
    title: str
    start: datetime
    end: datetime
    url: str
    venue: str = ""
    address: str = ""
    description: str = ""
    image: str = ""


def load_config(path: Path | None = None) -> SyncConfig:
    path = path or ROOT / "config" / "event-sync.json"
    try:
        return SyncConfig.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise EventSyncError(f"The event sync file {path} needs fixing: {exc}") from exc


def sites_for(urls: list[str], shop: Shop) -> list[Site]:
    """What each page is, from its address."""
    sites: list[Site] = []
    for url in urls:
        parts = urlsplit(url)
        host = (parts.hostname or "").removeprefix("www.")
        kind, name = "browser", host.split(".")[-2 if host.count(".") == 1 else 0].capitalize()
        if host == shop.domain and "/products/" in parts.path:
            kind, name = "shop", shop.name
        elif host == "meetup.com" or host.startswith("eventbrite."):
            kind = "meetup" if host == "meetup.com" else "eventbrite"
        elif host in ("luma.com", "lu.ma") and parts.path.startswith("/user/"):
            kind, name = "luma", "Luma"
        if any(s.name == name for s in sites):
            name = f"{name} ({url})"
        sites.append(Site(name=name, kind=kind, url=url))
    return sites


def within_limit(missing: list[Show], listed: set[datetime], limit: int, tz: ZoneInfo) -> list[Show]:
    """The missing shows, earliest first, that still fit in their month."""
    used = Counter(f"{start.astimezone(tz):%Y-%m}" for start in listed)
    fits = []
    for show in missing:
        month = f"{show.start.astimezone(tz):%Y-%m}"
        if used[month] < limit:
            used[month] += 1
            fits.append(show)
    return fits


def ld_events(html: str) -> list[dict[str, Any]]:
    """Every schema.org event with a start time anywhere in a page's structured data."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if str(node.get("@type", "")).endswith("Event") and node.get("startDate"):
                found.append(node)
            for value in node.values():
                walk(value)

    for block in _LD.findall(html):
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return found


async def read_in_browser(browser: Any, owner: str, url: str) -> str:
    """The page's structured data, read in Joe's Chrome: OpenComedy refuses plain web readers."""
    page = await browser.page(owner)
    await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    await page.wait_for_timeout(2_500)
    return str(await page.evaluate(LD_JS))


def source_shows(html: str, url: str, at: datetime) -> list[Show]:
    """The upcoming shows on the source page. No shows is an error: more likely a changed page than an empty diary."""
    shows: dict[datetime, Show] = {}
    for event in ld_events(html):
        start = datetime.fromisoformat(event["startDate"])
        if start <= at or str(event.get("eventStatus", "")).endswith(("Cancelled", "Postponed")):
            continue
        if not event.get("endDate"):
            raise EventSyncError(f"The show on {start:%d %b %Y} has no end time on {url}.")
        place = event.get("location") or {}
        address = place.get("address") or {}
        image = event.get("image") or ""
        shows[start] = Show(
            title=event["name"], start=start, end=datetime.fromisoformat(event["endDate"]), url=event.get("url") or url,
            venue=place.get("name") or "", description=event.get("description") or "",
            address=", ".join(filter(None, (address.get(k) for k in
                                            ("streetAddress", "addressLocality", "postalCode")))),
            image=(image[0] if image else "") if isinstance(image, list) else image,
        )  # fmt: skip
    if not shows:
        raise EventSyncError(
            f"No upcoming events could be read from {url}. OpenComedy, Eventbrite and a Meetup group's main page work."
        )
    return [shows[start] for start in sorted(shows)]


async def listed_starts(http: httpx.AsyncClient, site: Site) -> set[datetime]:
    """The start times a public event page lists."""
    from task_agent.event_feeds import luma_events, meetup_events  # it imports the task list, which imports this

    if site.kind == "luma":
        return {
            start for _, start, _ in await luma_events(http, urlsplit(site.url).path.rstrip("/").rsplit("/", 1)[-1])
        }
    if site.kind == "meetup":
        return {start for _, start, _ in await meetup_events(http, site.url)}
    response = await http.get(site.url, follow_redirects=True)
    response.raise_for_status()
    events = ld_events(response.text)
    if not events:  # an empty collection and a blocked page look the same: let the agent look
        raise EventSyncError("no event data on the page")
    return {datetime.fromisoformat(e["startDate"]) for e in events}


# ── the shop ────────────────────────────────────────────────────────────────


def ticket_name(show: Show, tz: ZoneInfo) -> str:
    """The shop's name for a date, as on the tickets already there: "3 January 2027, 4–6 pm GMT"."""
    start, end = show.start.astimezone(tz), show.end.astimezone(tz)

    def clock(t: datetime) -> str:
        return f"{t:%I}".lstrip("0") + (f":{t:%M}" if t.minute else "")

    first = clock(start) + ("" if f"{start:%p}" == f"{end:%p}" else f" {start:%p}".lower())
    return f"{start.day} {start:%B %Y}, {first}–{clock(end)} {f'{end:%p}'.lower()} {start:%Z}"


async def shop_login(http: httpx.AsyncClient, shop: Shop) -> tuple[str, str]:
    """(shop domain, Admin API token), from the store login the live server uses."""
    db = sqlite3.connect(f"file:{(ROOT / shop.database).resolve()}?mode=ro", uri=True)
    try:
        row = db.execute(
            "SELECT myshopify_domain, client_id, client_secret FROM stores WHERE id = ?", (shop.store_id,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise EventSyncError(f"There's no store '{shop.store_id}' in the server database.")
    response = await http.post(
        f"https://{row[0]}/admin/oauth/access_token",
        data={"grant_type": "client_credentials", "client_id": row[1], "client_secret": row[2]},
    )
    response.raise_for_status()
    return row[0], response.json()["access_token"]


PRODUCT = """query($handle: String!) {
  productByHandle(handle: $handle) {
    id options { name }
    variants(first: 250) { nodes { title price inventoryPolicy taxable inventoryItem { requiresShipping } } }
  }
  locations(first: 1) { nodes { id } }
}"""
ADD_DATES = """mutation($id: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkCreate(productId: $id, variants: $variants) {
    productVariants { title } userErrors { message }
  }
}"""


async def sync_shop(
    http: httpx.AsyncClient, shop: Shop, url: str, shows: list[Show], tz: ZoneInfo
) -> tuple[list[str], str]:
    """Add a ticket for each show whose date has none, copied from the newest ticket. Returns (added, note)."""
    domain, token = await shop_login(http, shop)

    async def gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        response = await http.post(
            f"https://{domain}/admin/api/{shop.api_version}/graphql.json",
            headers={"X-Shopify-Access-Token": token},
            json={"query": query, "variables": variables},
        )
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise EventSyncError(f"Shopify said: {json.dumps(body['errors'])[:300]}")
        return body["data"]

    data = await gql(PRODUCT, {"handle": urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]})
    product = data["productByHandle"]
    if not product or len(product["options"]) != 1 or not product["variants"]["nodes"]:
        raise EventSyncError("The ticket product is missing, or its only option is no longer the date.")
    tickets = {v["title"]: v for v in product["variants"]["nodes"]}
    missing, notes = [], []
    for show in shows:
        name = ticket_name(show, tz)
        same_day = [t for t in tickets if t.split(",")[0] == name.split(",")[0]]
        if not same_day:
            missing.append(name)
        elif name not in same_day:
            notes.append(f"The shop says “{same_day[0]}” but the events page says “{name}”: check which is right.")
    if missing:
        like = product["variants"]["nodes"][-1]
        result = (await gql(ADD_DATES, {"id": product["id"], "variants": [
            {
                "optionValues": [{"optionName": product["options"][0]["name"], "name": name}],
                "price": like["price"], "inventoryPolicy": like["inventoryPolicy"], "taxable": like["taxable"],
                "inventoryItem": {"tracked": True, "requiresShipping": like["inventoryItem"]["requiresShipping"]},
                "inventoryQuantities": [
                    {"availableQuantity": shop.tickets_per_show, "locationId": data["locations"]["nodes"][0]["id"]}
                ],
            }
            for name in missing
        ]}))["productVariantsBulkCreate"]  # fmt: skip
        if result["userErrors"]:
            raise EventSyncError("Shopify said: " + "; ".join(e["message"] for e in result["userErrors"]))
    return missing, " ".join(notes)
