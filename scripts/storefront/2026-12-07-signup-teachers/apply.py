#!/usr/bin/env python3
"""Shorter homepage hero, an email signup (footer form plus an announcement that links to it),
and a teachers & practitioners page with its own code and menu link. Settings are in plan.json.

Dry run (default) prints what would change. Live theme files and the menu are saved to
themes/live-snapshots/<date>-before/ before anything is written, and to <date>-after/ after.

Usage (from the repo root, production database):
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-07-signup-teachers/apply.py [--apply]
"""
import datetime, json, pathlib, re, sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PLAN = json.loads((HERE / "plan.json").read_text())
# Same shop, same login and same Shopify API version as the 4 Dec change: use its helpers.
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import APPLY, gql, mutate  # noqa: E402


def snapshot(kind, name, text):
    path = ROOT / f"{PLAN['snapshot_dir']}-{kind}" / name
    if kind == "before" and path.exists():
        return  # keep the first, true original when the script is run again
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def theme():
    print("Theme")
    hero, s = PLAN["hero"], PLAN["signup"]
    a = s["announcement"]
    theme_id = gql("{ themes(first:1, roles:[MAIN]){ nodes{ id } } }")["themes"]["nodes"][0]["id"]
    names = [hero["template"], s["footer_file"], a["file"]]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:10){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""", {"t": theme_id, "f": names})["theme"]["files"]["nodes"]
    live = {n["filename"]: n["body"]["content"] for n in nodes}
    liquid = (HERE / s["liquid_file"]).read_text().replace("__CODE__", s["code"]).replace("__ANCHOR__", s["anchor"])
    for name in names:
        snapshot("before", name, live[name])
        data = json.loads(re.sub(r"^\s*/\*.*?\*/\s*", "", live[name], flags=re.S))
        if name == hero["template"]:
            data["sections"][hero["section"]]["settings"]["slide_height"] = hero["slide_height"]
        if name == s["footer_file"]:
            group = data["sections"][s["footer_section"]]["blocks"][s["footer_group"]]
            group["blocks"][s["block_id"]] = {"type": "custom-liquid", "settings": {"custom_liquid": liquid}}
            if s["block_id"] not in group["block_order"]:
                group["block_order"].append(s["block_id"])
        if name == a["file"]:
            bar = data["sections"][a["section"]]
            settings = dict(bar["blocks"][a["copy_settings_from"]]["settings"], text=a["text"], link="#" + s["anchor"])
            bar["blocks"][a["block_id"]] = {"type": "_announcement", "settings": settings, "blocks": {}}
            if a["block_id"] not in bar["block_order"]:
                bar["block_order"].append(a["block_id"])
        text = json.dumps(data, indent=2, ensure_ascii=False)
        snapshot("after", name, text)
        print(f"  {name}: {'write' if APPLY else 'would write'}")
        out = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
          upsertedThemeFiles{filename} userErrors{filename code message} } }""",
                     {"t": theme_id, "f": [{"filename": name, "body": {"type": "TEXT", "value": text}}]}, "themeFilesUpsert")
        if out is not None and not out["upsertedThemeFiles"]:
            raise SystemExit(f"{name} was not written: " + json.dumps(out)[:600])


def signup_code_exists():
    code = PLAN["signup"]["code"]
    if not gql("query($c:String!){ codeDiscountNodeByCode(code:$c){ id } }", {"c": code})["codeDiscountNodeByCode"]:
        raise SystemExit(f"The signup form shows the code {code}, but Shopify has no such discount.")


def teachers_discount():
    d = PLAN["teachers"]["discount"]
    if gql("query($c:String!){ codeDiscountNodeByCode(code:$c){ id } }", {"c": d["code"]})["codeDiscountNodeByCode"]:
        print(f"Discount {d['code']}: already there")
        return
    print(f"Discount {d['code']}: create, {d['percent']}% off everything, every order")
    mutate("""mutation($d:DiscountCodeBasicInput!){ discountCodeBasicCreate(basicCodeDiscount:$d){
      codeDiscountNode{id} userErrors{field code message} } }""", {"d": {
        "title": d["title"], "code": d["code"],
        "startsAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "context": {"all": "ALL"},  # open to every customer, like the shop's other codes
        "customerGets": {"value": {"percentage": d["percent"] / 100}, "items": {"all": True}},
        "appliesOncePerCustomer": d["once_per_customer"],
        "combinesWith": {"orderDiscounts": False, "productDiscounts": False, "shippingDiscounts": False},
    }}, "discountCodeBasicCreate")


def teachers_page():
    p, d = PLAN["teachers"]["page"], PLAN["teachers"]["discount"]
    body = (HERE / p["body_file"]).read_text().replace("__CODE__", d["code"]).replace("__PERCENT__", str(d["percent"]))
    found = gql("query($q:String!){ pages(first:1, query:$q){ nodes{ id } } }", {"q": "handle:" + p["handle"]})["pages"]["nodes"]
    page = {"title": p["title"], "handle": p["handle"], "body": body, "isPublished": True}
    if found:
        print(f"Page {p['handle']}: update")
        mutate("mutation($id:ID!,$p:PageUpdateInput!){ pageUpdate(id:$id,page:$p){ userErrors{field message} } }",
               {"id": found[0]["id"], "p": page}, "pageUpdate")
        return found[0]["id"]
    print(f"Page {p['handle']}: create")
    made = mutate("mutation($p:PageCreateInput!){ pageCreate(page:$p){ page{id} userErrors{field message} } }", {"p": page}, "pageCreate")
    return made["page"]["id"] if made else None


def teachers_menu(page_id):
    m = PLAN["teachers"]["menu"]
    item = "id title type url resourceId"
    current = next(x for x in gql("{ menus(first:30){ nodes{ id handle title items{ %s items{ %s items{ %s } } } } } }"
                                  % (item, item, item))["menus"]["nodes"] if x["handle"] == m["handle"])
    snapshot("before", "menu.json", json.dumps(current, indent=1))

    def keep(i):
        out = {"id": i["id"], "title": i["title"], "type": i["type"], "items": [keep(c) for c in i.get("items", [])]}
        out.update({"resourceId": i["resourceId"]} if i["resourceId"] else {"url": i["url"]})
        return out

    items = [keep(i) for i in current["items"]]
    titles = [i["title"] for i in items]
    if m["title"] in titles:
        print(f"Menu: '{m['title']}' already there")
        return
    items.insert(titles.index(m["before"]), {"title": m["title"], "type": "PAGE", "resourceId": page_id, "items": []})
    snapshot("after", "menu.json", json.dumps(items, indent=1))
    print("Menu:", " | ".join(i["title"] for i in items))
    mutate("mutation($id:ID!,$t:String!,$h:String!,$i:[MenuItemUpdateInput!]!){ menuUpdate(id:$id,title:$t,handle:$h,items:$i){ userErrors{field message} } }",
           {"id": current["id"], "t": current["title"], "h": current["handle"], "i": items}, "menuUpdate")


if __name__ == "__main__":
    print("APPLYING to the live shop" if APPLY else "DRY RUN (add --apply to change the live shop)")
    signup_code_exists()
    theme()
    teachers_discount()
    teachers_menu(teachers_page())
