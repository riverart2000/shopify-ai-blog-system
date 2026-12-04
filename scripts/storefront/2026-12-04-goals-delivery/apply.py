#!/usr/bin/env python3
"""Shop-by-goal collections, plain main menu, top-rated picks first on the homepage,
and a dated delivery estimate by the buy button. Everything it does is listed in plan.json.

Dry run (default) prints what would change. Live theme files and the menu are saved to
themes/live-snapshots/<date>-before/ before anything is written, and to <date>-after/ after.

Usage (from the repo root, production database):
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-04-goals-delivery/apply.py [--apply]
"""
import json, os, pathlib, re, sqlite3, sys, urllib.parse, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PLAN = json.loads((HERE / "plan.json").read_text())
APPLY = "--apply" in sys.argv
if not os.environ.get("DB_PATH"):
    raise SystemExit("Set DB_PATH to the server database that holds the store's Shopify credentials.")

# immutable=1: read the live database without taking locks or writing beside it.
_db = sqlite3.connect(f"file:{pathlib.Path(os.environ['DB_PATH']).resolve()}?immutable=1", uri=True)
DOMAIN, _cid, _secret = _db.execute(
    "select myshopify_domain, client_id, client_secret from stores where id=?", (PLAN["store_id"],)).fetchone()
_body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": _cid, "client_secret": _secret}).encode()
TOKEN = json.load(urllib.request.urlopen(urllib.request.Request(
    f"https://{DOMAIN}/admin/oauth/access_token", data=_body)))["access_token"]


def gql(query, variables=None):
    req = urllib.request.Request(
        f"https://{DOMAIN}/admin/api/{PLAN['api_version']}/graphql.json",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"X-Shopify-Access-Token": TOKEN, "Content-Type": "application/json"})
    out = json.load(urllib.request.urlopen(req))
    if out.get("errors"):
        raise SystemExit("Shopify error: " + json.dumps(out["errors"])[:800])
    return out["data"]


def mutate(query, variables, field):
    """Run a mutation only with --apply; stop on Shopify's userErrors."""
    if not APPLY:
        return None
    out = gql(query, variables)[field]
    if out.get("userErrors"):
        raise SystemExit(f"{field} failed: " + json.dumps(out["userErrors"])[:800])
    return out


def active_products():
    ns, d = PLAN["delivery"]["metafield_namespace"], PLAN["delivery"]
    out, cursor = [], None
    while True:
        page = gql("""query($c:String,$ns:String!,$kmin:String!,$kmax:String!,$kit:String!){
          products(first:100, after:$c, query:"status:active"){ pageInfo{hasNextPage endCursor}
            nodes{ id handle title productType tags
              dmin: metafield(namespace:$ns,key:$kmin){value} dmax: metafield(namespace:$ns,key:$kmax){value}
              kit: metafield(namespace:$ns,key:$kit){value} } } }""",
                   {"c": cursor, "ns": ns, "kmin": d["metafield_min"], "kmax": d["metafield_max"],
                    "kit": d["kit_components_metafield"]})["products"]
        out += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return out
        cursor = page["pageInfo"]["endCursor"]


def collection_id(handle):
    node = gql("query($h:String!){ collectionByHandle(handle:$h){ id } }", {"h": handle})["collectionByHandle"]
    return node["id"] if node else None


def create_collection(handle, title, description, extra):
    """Create and put on the Online Store unless the handle already exists."""
    if collection_id(handle):
        print(f"  collection {handle}: already there")
        return
    print(f"  collection {handle}: create '{title}'")
    made = mutate("mutation($i:CollectionInput!){ collectionCreate(input:$i){ collection{id} userErrors{field message} } }",
                  {"i": {"handle": handle, "title": title, "descriptionHtml": f"<p>{description}</p>", **extra}},
                  "collectionCreate")
    if made:
        mutate("mutation($id:ID!,$p:[PublicationInput!]!){ publishablePublish(id:$id,input:$p){ userErrors{field message} } }",
               {"id": made["collection"]["id"], "p": [{"publicationId": online_store_publication()}]}, "publishablePublish")


def online_store_publication():
    nodes = gql("{ publications(first:30){ nodes{ id name } } }")["publications"]["nodes"]
    return next(n["id"] for n in nodes if n["name"] == "Online Store")


# ---- 1. goal tags and collections -------------------------------------------------
def goals(products):
    print("Goals")
    by_type, by_handle, prefix = PLAN["goals_by_product_type"], PLAN["goals_by_handle"], PLAN["goal_tag_prefix"]
    unmapped = [p["handle"] for p in products if p["handle"] not in by_handle
                and p["productType"] not in by_type and p["productType"] not in PLAN["no_goal_product_types"]]
    if unmapped:
        raise SystemExit("No goal set in plan.json for these products' types: " + ", ".join(unmapped))
    counts = dict.fromkeys(PLAN["goals"], 0)
    for p in products:
        wanted = by_handle.get(p["handle"]) or by_type.get(p["productType"], [])
        for g in wanted:
            counts[g] += 1
        missing = [prefix + g for g in wanted if prefix + g not in p["tags"]]
        if missing:
            mutate("mutation($id:ID!,$t:[String!]!){ tagsAdd(id:$id,tags:$t){ userErrors{field message} } }",
                   {"id": p["id"], "t": missing}, "tagsAdd")
    print("  products per goal:", counts)
    for handle, goal in PLAN["goals"].items():
        rule = {"column": "TAG", "relation": "EQUALS", "condition": prefix + handle}
        create_collection(handle, goal["title"], goal["description"],
                          {"ruleSet": {"appliedDisjunctively": False, "rules": [rule]}})


# ---- 2. top-rated picks -----------------------------------------------------------
def top_picks(products):
    print("Top picks")
    picks = []
    for start in PLAN["top_picks"]["product_titles"]:
        found = [p for p in products if p["title"].startswith(start)]
        if len(found) != 1:
            raise SystemExit(f"top_picks title '{start}' matches {len(found)} products, need exactly 1")
        picks.append(found[0]["id"])
    t = PLAN["top_picks"]
    create_collection(t["handle"], t["title"], t["description"], {"products": picks, "sortOrder": "MANUAL"})


# ---- 3. delivery days -------------------------------------------------------------
def delivery(products):
    print("Delivery days")
    d = PLAN["delivery"]
    quotes = json.loads((HERE / d["quotes_file"]).read_text())
    days = {}
    for p in products:
        q = quotes.get(p["handle"], {}).get("quotes")
        if q:
            cheapest = min(q, key=lambda x: float(x["amount"]))
            days[p["id"]] = (cheapest["min_days"] + d["dispatch_days"][0], cheapest["max_days"] + d["dispatch_days"][1])
    for p in products:  # a kit arrives when its slowest part does
        if p["kit"]:
            parts = [days.get(c["product"]) for c in json.loads(p["kit"]["value"])]
            if parts and all(parts):
                days[p["id"]] = (max(x[0] for x in parts), max(x[1] for x in parts))
    spread = {}
    for v in days.values():
        spread[f"{v[0]}-{v[1]}"] = spread.get(f"{v[0]}-{v[1]}", 0) + 1
    print(f"  {len(days)} of {len(products)} products get an estimate; days shown:", dict(sorted(spread.items())))
    ns = d["metafield_namespace"]
    for key, name in ((d["metafield_min"], "Delivery days (fastest)"), (d["metafield_max"], "Delivery days (slowest)")):
        if APPLY:  # a definition makes the number editable on the product page in Shopify admin
            out = gql("""mutation($d:MetafieldDefinitionInput!){ metafieldDefinitionCreate(definition:$d){ userErrors{code message} } }""",
                      {"d": {"namespace": ns, "key": key, "name": name, "type": "number_integer", "ownerType": "PRODUCT", "pin": True}})
            errors = [e for e in out["metafieldDefinitionCreate"]["userErrors"] if e["code"] != "TAKEN"]
            if errors:
                raise SystemExit("metafieldDefinitionCreate failed: " + json.dumps(errors))
    by_id = {p["id"]: p for p in products}
    sets = []
    for pid, (lo, hi) in days.items():
        p = by_id[pid]
        if (p["dmin"] or {}).get("value") != str(lo) or (p["dmax"] or {}).get("value") != str(hi):
            sets += [{"ownerId": pid, "namespace": ns, "key": d["metafield_min"], "type": "number_integer", "value": str(lo)},
                     {"ownerId": pid, "namespace": ns, "key": d["metafield_max"], "type": "number_integer", "value": str(hi)}]
    print(f"  {len(sets) // 2} products to write")
    for i in range(0, len(sets), 24):
        mutate("mutation($m:[MetafieldsSetInput!]!){ metafieldsSet(metafields:$m){ userErrors{field message} } }",
               {"m": sets[i:i + 24]}, "metafieldsSet")


# ---- 4. theme ---------------------------------------------------------------------
def snapshot(kind, name, text):
    path = ROOT / f"{PLAN['snapshot_dir']}-{kind}" / name
    if kind == "before" and path.exists():
        return  # keep the first, true original when the script is run again
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def blocks(node):
    """Every (parent, block id, block) below a section or block."""
    for bid, block in (node.get("blocks") or {}).items():
        yield node, bid, block
        yield from blocks(block)


def theme():
    print("Theme")
    d, t = PLAN["delivery"], PLAN["top_picks"]
    theme_id = gql("{ themes(first:1, roles:[MAIN]){ nodes{ id name } } }")["themes"]["nodes"][0]["id"]
    names = d["product_templates"] + ["templates/index.json"]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:20){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""", {"t": theme_id, "f": names})["theme"]["files"]["nodes"]
    live = {n["filename"]: n["body"]["content"] for n in nodes}
    missing = [n for n in names if n not in live]
    if missing:
        raise SystemExit("Theme files not found: " + ", ".join(missing))
    liquid = (HERE / d["liquid_file"]).read_text()
    for name in names:
        snapshot("before", name, live[name])
        data = json.loads(re.sub(r"^\s*/\*.*?\*/\s*", "", live[name], flags=re.S))
        if name == "templates/index.json":
            section = data["sections"][t["homepage_section"]]
            section["settings"]["collection"] = t["handle"]
            for parent, bid, block in blocks(section):
                if block["type"] == "_product-list-text":
                    block["settings"]["text"] = t["heading_html"]
                if block["type"] == "button":
                    block["settings"]["link"] = f"shopify://collections/{t['handle']}"
                if block["type"] == "product-title" and "card_reviews" not in parent["blocks"]:
                    parent["blocks"]["card_reviews"] = {"type": "review", "settings": {}}
                    order = parent.setdefault("block_order", list(parent["blocks"]))
                    if "card_reviews" in order:
                        order.remove("card_reviews")
                    order.insert(order.index(bid) + 1, "card_reviews")
                    break
            data["order"].remove(t["homepage_section"])
            data["order"].insert(data["order"].index(t["place_after_section"]) + 1, t["homepage_section"])
        else:
            placed = False
            for section in data["sections"].values():
                for parent, bid, block in list(blocks(section)):
                    if block["type"] == "buy-buttons":
                        parent["blocks"][d["block_id"]] = {"type": "custom-liquid", "settings": {"custom_liquid": liquid}}
                        order = parent["block_order"]
                        if d["block_id"] in order:
                            order.remove(d["block_id"])
                        order.insert(order.index(bid) + 1, d["block_id"])
                        placed = True
            if not placed:
                raise SystemExit(f"No buy-buttons block in {name}")
        text = json.dumps(data, indent=2, ensure_ascii=False)
        snapshot("after", name, text)
        print(f"  {name}: {'write' if APPLY else 'would write'}")
        out = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
          upsertedThemeFiles{filename} userErrors{filename code message} } }""",
                     {"t": theme_id, "f": [{"filename": name, "body": {"type": "TEXT", "value": text}}]}, "themeFilesUpsert")
        if out is not None and not out["upsertedThemeFiles"]:
            raise SystemExit(f"{name} was not written: " + json.dumps(out)[:600])


# ---- 5. main menu -----------------------------------------------------------------
def menu():
    print("Menu")
    item = "id title type url resourceId"
    current = next(m for m in gql("{ menus(first:30){ nodes{ id handle title items{ %s items{ %s items{ %s } } } } } }"
                                  % (item, item, item))["menus"]["nodes"] if m["handle"] == PLAN["menu"]["handle"])
    snapshot("before", "menu.json", json.dumps(current, indent=1))
    old = {}
    def index(items):
        for i in items:
            old[i["title"]] = i
            index(i.get("items", []))
    index(current["items"])

    def build(spec):
        if "keep" in spec:
            if spec["keep"] not in old:
                raise SystemExit(f"Menu item to keep not found: {spec['keep']}")
            o = old[spec["keep"]]
            out = {"id": o["id"], "title": spec["title"], "type": o["type"]}
            out.update({"resourceId": o["resourceId"]} if o["resourceId"] else {"url": o["url"]})
        elif "collection" in spec:
            cid = collection_id(spec["collection"])
            if not cid and APPLY:
                raise SystemExit(f"Menu collection not found: {spec['collection']}")
            out = {"title": spec["title"], "type": "COLLECTION", "resourceId": cid}
        else:
            out = {"title": spec["title"], "type": "HTTP", "url": spec["url"]}
        out["items"] = [build(s) for s in spec.get("items", [])]
        return out

    items = [build(s) for s in PLAN["menu"]["items"]]
    snapshot("after", "menu.json", json.dumps(items, indent=1))
    for i in items:
        print("  " + i["title"] + (": " + ", ".join(c["title"] for c in i["items"]) if i["items"] else ""))
    mutate("mutation($id:ID!,$t:String!,$h:String!,$i:[MenuItemUpdateInput!]!){ menuUpdate(id:$id,title:$t,handle:$h,items:$i){ userErrors{field message} } }",
           {"id": current["id"], "t": current["title"], "h": current["handle"], "i": items}, "menuUpdate")


if __name__ == "__main__":
    print("APPLYING to the live shop" if APPLY else "DRY RUN (add --apply to change the live shop)")
    products = active_products()
    goals(products)
    top_picks(products)
    delivery(products)
    theme()
    menu()
