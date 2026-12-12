#!/usr/bin/env python3
"""Christmas polish for the live shop, built around the Christmas discount code:
a digital gift card, a curated Gifts page, cleaner lead photos, the code in the announcement bar,
the homepage hero and gift sections, and an offer line above the buy button on product pages.

Everything it changes is listed in plan.json. The discount's percentage and end date are read
from the code in Shopify, so the shop never shows a number the checkout does not honour.
Dry run by default; --apply changes the live shop. Safe to run again.

  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-12-christmas/apply.py [--apply]
"""
import datetime, json, pathlib, re, sys, time, urllib.parse

import requests

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PLAN = json.loads((HERE / "plan.json").read_text())

# Same shop, same login and same Shopify API version as the 4 Dec change: use its helpers.
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import APPLY, blocks, gql, mutate  # noqa: E402


def snapshot(kind, name, text):
    path = ROOT / f"{PLAN['snapshot_dir']}-{kind}" / name
    if kind == "before" and path.exists():
        return  # keep the first, true original when the script is run again
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def wait(job):
    """Shopify sorts, removes and reorders in the background; the next step needs it finished."""
    while job and not job["done"]:
        time.sleep(1)
        job = gql("query($id:ID!){ job(id:$id){ id done } }", {"id": job["id"]})["job"]


def product(handle):
    return gql("""query($h:String!){ productByHandle(handle:$h){ id title status
      media(first:50){ nodes{ id } } } }""", {"h": handle})["productByHandle"]


# ---- the offer ---------------------------------------------------------------------
def offer():
    code = PLAN["offer"]["code"]
    node = gql("""query($c:String!){ codeDiscountNodeByCode(code:$c){ codeDiscount{ ... on DiscountCodeBasic{
      status endsAt customerGets{ value{ ... on DiscountPercentage{ percentage } } } } } } }""", {"c": code})["codeDiscountNodeByCode"]
    d = node and node["codeDiscount"]
    if not d or d["status"] != "ACTIVE" or not d["endsAt"] or "percentage" not in d["customerGets"]["value"]:
        raise SystemExit(f"{code} must be an active percentage code with an end date: " + json.dumps(d))
    ends = datetime.datetime.fromisoformat(d["endsAt"].replace("Z", "+00:00"))
    found = {"code": code, "percent": round(d["customerGets"]["value"]["percentage"] * 100),
             "ends_unix": int(ends.timestamp()), "ends": f"{ends.day} {ends:%B}"}
    print(f"Offer: {code}, {found['percent']}% off, ends {found['ends']}")
    return found


def fill(text, o, path=None):
    """Put the offer into plan.json wording; `path` makes a link that applies the code, then opens that page."""
    if path:
        text = text.replace("__PATH__", urllib.parse.quote(path, safe=""))
    return (text.replace("__CODE__", o["code"]).replace("__PERCENT__", str(o["percent"]))
            .replace("__ENDS_UNIX__", str(o["ends_unix"])).replace("__ENDS__", o["ends"]))


# ---- 1. gift card ------------------------------------------------------------------
def upload(path, alt):
    """Hand the picture to Shopify and get back the address a product can use."""
    target = gql("""mutation($i:[StagedUploadInput!]!){ stagedUploadsCreate(input:$i){
      stagedTargets{ url resourceUrl parameters{ name value } } userErrors{ field message } } }""",
                 {"i": [{"resource": "IMAGE", "filename": path.name, "mimeType": "image/png",
                         "httpMethod": "POST", "fileSize": str(path.stat().st_size)}]})["stagedUploadsCreate"]
    if target["userErrors"]:
        raise SystemExit("stagedUploadsCreate failed: " + json.dumps(target["userErrors"]))
    t = target["stagedTargets"][0]
    sent = requests.post(t["url"], data={p["name"]: p["value"] for p in t["parameters"]},
                         files={"file": (path.name, path.read_bytes(), "image/png")}, timeout=60)
    sent.raise_for_status()
    return {"originalSource": t["resourceUrl"], "mediaContentType": "IMAGE", "alt": alt}


def create_gift_card(g, labels):
    return mutate("""mutation($p:ProductCreateInput!,$m:[CreateMediaInput!]){ productCreate(product:$p, media:$m){
      product{ id } userErrors{ field message } } }""",
                  {"p": {"title": g["title"], "handle": g["handle"], "descriptionHtml": g["description_html"],
                         "productType": g["product_type"], "giftCard": True, "status": "DRAFT",
                         "productOptions": [{"name": g["option_name"], "values": [{"name": n} for n in labels]}]},
                   "m": [upload(HERE / g["image_file"], g["image_alt"])]}, "productCreate")["product"]["id"]


def gift_card():
    g = PLAN["gift_card"]
    print("Gift card")
    found = product(g["handle"])
    if found and found["status"] == "ACTIVE":
        print("  already there")
        return found["id"]
    if found:
        raise SystemExit(f"  {g['handle']} exists but is {found['status']}: finish or delete it in Shopify first")
    labels = [g["amount_label"].replace("__AMOUNT__", str(a)) for a in g["amounts"]]
    print("  amounts:", ", ".join(labels), "" if APPLY else "(would create)")
    if not APPLY:
        return None
    # Draft until it is complete; sales channels only take active products.
    try:
        pid = create_gift_card(g, labels)
    except SystemExit as refused:
        print(f"  NOT created ({refused}). Switch gift cards on in the Shopify admin, then run this again.")
        return None
    mutate("""mutation($id:ID!,$v:[ProductVariantsBulkInput!]!){
      productVariantsBulkCreate(productId:$id, variants:$v, strategy:REMOVE_STANDALONE_VARIANT){ userErrors{ field message } } }""",
           {"id": pid, "v": [{"price": f"{a:.2f}", "optionValues": [{"optionName": g["option_name"], "name": n}],
                              "inventoryItem": {"tracked": False, "requiresShipping": False}}
                             for a, n in zip(g["amounts"], labels)]}, "productVariantsBulkCreate")
    mutate("mutation($p:ProductUpdateInput!){ productUpdate(product:$p){ userErrors{ field message } } }",
           {"p": {"id": pid, "status": "ACTIVE"}}, "productUpdate")
    # A product shows in a country only when it is on the Online Store and in that market's catalogue.
    seen = gql("""{ publications(first:30){ nodes{ id name } }
      catalogs(first:20, type:MARKET){ nodes{ title status publication{ id } } } }""")
    pubs = [n["id"] for n in seen["publications"]["nodes"] if n["name"] == g["channel"]]
    pubs += [c["publication"]["id"] for c in seen["catalogs"]["nodes"] if c["status"] == "ACTIVE" and c["publication"]]
    mutate("mutation($id:ID!,$p:[PublicationInput!]!){ publishablePublish(id:$id,input:$p){ userErrors{field message} } }",
           {"id": pid, "p": [{"publicationId": p} for p in pubs]}, "publishablePublish")
    print(f"  created, on {len(pubs)} publications")
    return pid


# ---- 2. Gifts page -----------------------------------------------------------------
def gifts(gift_card_id):
    g = PLAN["gifts"]
    print("Gifts page")
    col = gql("""query($h:String!){ collectionByHandle(handle:$h){ id sortOrder
      products(first:250){ nodes{ id handle } } } }""", {"h": g["collection"]})["collectionByHandle"]
    inside = {p["handle"]: p["id"] for p in col["products"]["nodes"]}
    snapshot("before", "gifts-collection.json", json.dumps({"sortOrder": col["sortOrder"], "products": list(inside)}, indent=1))

    remove = [inside[h] for h in g["remove"] if h in inside]
    first, add = [], []
    for h in g["first"]:
        pid = inside.get(h) or (gift_card_id if h == PLAN["gift_card"]["handle"] else (product(h) or {}).get("id"))
        if not pid:
            if h != PLAN["gift_card"]["handle"]:
                raise SystemExit(f"  no product with handle {h}")
            continue  # the gift card does not exist yet
        first.append(pid)
        if h not in inside:
            add.append(pid)
    print(f"  {len(inside)} products now; take out {len(remove)}, add {len(add)}, curated order for the first {len(first)}")

    if col["sortOrder"] != "MANUAL":
        out = mutate("mutation($i:CollectionInput!){ collectionUpdate(input:$i){ job{ id done } userErrors{ field message } } }",
                     {"i": {"id": col["id"], "sortOrder": "MANUAL"}}, "collectionUpdate")
        wait(out and out["job"])
    if add:
        mutate("mutation($id:ID!,$p:[ID!]!){ collectionAddProducts(id:$id, productIds:$p){ userErrors{ field message } } }",
               {"id": col["id"], "p": add}, "collectionAddProducts")
    if remove:
        out = mutate("mutation($id:ID!,$p:[ID!]!){ collectionRemoveProducts(id:$id, productIds:$p){ job{ id done } userErrors{ field message } } }",
                     {"id": col["id"], "p": remove}, "collectionRemoveProducts")
        wait(out and out["job"])
    out = mutate("mutation($id:ID!,$m:[MoveInput!]!){ collectionReorderProducts(id:$id, moves:$m){ job{ id done } userErrors{ field message } } }",
                 {"id": col["id"], "m": [{"id": pid, "newPosition": str(i)} for i, pid in enumerate(first)]}, "collectionReorderProducts")
    wait(out and out["job"])


# ---- 3. lead photos ----------------------------------------------------------------
def lead_photos():
    """Supplier photos with text on them make the shop look cheap: put a clean photo first."""
    print("Lead photos")
    before = {}
    for handle, media_id in PLAN["lead_photos"].items():
        p = product(handle)
        order = [m["id"] for m in p["media"]["nodes"]]
        before[handle] = order
        if media_id not in order:
            raise SystemExit(f"  {handle}: photo {media_id} is not on the product")
        if order[0] == media_id:
            print(f"  {p['title']}: already first")
            continue
        print(f"  {p['title']}: photo {order.index(media_id) + 1} becomes the lead photo")
        out = mutate("mutation($id:ID!,$m:[MoveInput!]!){ productReorderMedia(id:$id, moves:$m){ job{ id done } mediaUserErrors{ field message } } }",
                     {"id": p["id"], "m": [{"id": media_id, "newPosition": "0"}]}, "productReorderMedia")
        if out and out["mediaUserErrors"]:
            raise SystemExit("productReorderMedia failed: " + json.dumps(out["mediaUserErrors"]))
    snapshot("before", "lead-photos.json", json.dumps(before, indent=1))


# ---- 4. theme ----------------------------------------------------------------------
def by_type(node, kind):
    return [b for _, _, b in blocks(node) if b["type"] == kind]


def theme(o, has_gift_card):
    print("Theme")
    t = PLAN["theme"]
    a, home, po = t["announcement"], t["homepage"], t["product_offer"]
    link = lambda spec: spec.get("link") or fill(PLAN["offer"]["apply_link"], o, spec["link_path"])  # noqa: E731
    liquid = fill((HERE / po["liquid_file"]).read_text(), o)
    for name, value in po["colors"].items():
        liquid = liquid.replace(f"__{name.upper()}__", value)

    theme_id = gql("{ themes(first:1, roles:[MAIN]){ nodes{ id } } }")["themes"]["nodes"][0]["id"]
    names = [a["file"], home["file"]] + po["templates"]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:20){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""", {"t": theme_id, "f": names})["theme"]["files"]["nodes"]
    live = {n["filename"]: n["body"]["content"] for n in nodes}
    missing = [n for n in names if n not in live]
    if missing:
        raise SystemExit("Theme files not found: " + ", ".join(missing))

    for name in names:
        snapshot("before", name, live[name])
        data = json.loads(re.sub(r"^\s*/\*.*?\*/\s*", "", live[name], flags=re.S))
        if name == a["file"]:
            bar = data["sections"][a["section"]]["blocks"][a["block_id"]]["settings"]
            bar["text"], bar["link"] = fill(a["text"], o), link(a)
        elif name == home["file"]:
            hero = home["hero"]
            for slide_id, spec in hero["slides"].items():
                slide = data["sections"][hero["section"]]["blocks"][slide_id]
                slide["settings"]["overlay_color"] = hero["overlay_color"]
                texts = by_type(slide, "text")
                heading = next(b for b in texts if "<h1" in b["settings"]["text"])
                text = next(b for b in texts if b is not heading)
                heading["settings"]["text_color"] = hero["heading_color"]
                if spec.get("needs_gift_card") and not has_gift_card:
                    print(f"  {slide_id}: readable colours only; its gift card wording waits for the gift card")
                    continue
                heading["settings"]["text"] = f"<h1>{spec['heading']}</h1>"
                text["settings"]["text"] = f"<p>{fill(spec['text'], o)}</p>"
                by_type(slide, "button")[0]["settings"].update(label=spec["button"], link=link(spec))
            row = data["sections"][home["gift_row"]["section"]]
            row["settings"]["collection"] = home["gift_row"]["collection"]
            by_type(row, "button")[0]["settings"]["link"] = f"shopify://collections/{home['gift_row']['collection']}"
            feature = home["gift_feature"]
            found = {bid: b for _, bid, b in blocks(data["sections"][feature["section"]])}
            for bid, text in feature["texts"].items():
                found[bid]["settings"]["text"] = fill(text, o)
            found[feature["button"]["block_id"]]["settings"].update(
                label=fill(feature["button"]["label"], o), link=link(feature["button"]))
        else:
            placed = False
            for section in data["sections"].values():
                for parent, bid, block in list(blocks(section)):
                    if block["type"] == "buy-buttons":
                        parent["blocks"][po["block_id"]] = {"type": "custom-liquid", "settings": {"custom_liquid": liquid}}
                        order = parent["block_order"]
                        if po["block_id"] in order:
                            order.remove(po["block_id"])
                        order.insert(order.index(bid), po["block_id"])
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


if __name__ == "__main__":
    print("APPLYING to the live shop" if APPLY else "DRY RUN (add --apply to change the live shop)")
    o = offer()
    card = gift_card()
    gifts(card)
    lead_photos()
    theme(o, bool(card) or not APPLY)
