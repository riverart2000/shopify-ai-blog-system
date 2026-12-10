#!/usr/bin/env python3
"""Free guides page: a theme section listing the published free books (Social Autopilot → Free books),
a page template using it, the page itself and a footer link. Settings are in plan.json.

Refuses to run until at least one book is published, so the page never goes live empty.
Dry run (default) prints what would change. Live theme files and the menu are saved to
themes/live-snapshots/<date>-free-guides-before/ before anything is written, and to -after/ after.

Usage (from the repo root, production database):
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-10-free-guides/apply.py [--apply]
"""
import json, pathlib, re, sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PLAN = json.loads((HERE / "plan.json").read_text())
# Same shop, same login and same Shopify API version as the 4 Dec change: use its helpers.
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import APPLY, gql, mutate  # noqa: E402


def snapshot(kind, name, text):
    path = ROOT / f"{PLAN['snapshot_dir']}-{kind}" / name.replace("/", "__")
    if kind == "before" and path.exists():
        return  # keep the first, true original when the script is run again
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def published_books():
    ns, key = PLAN["list"]["namespace"], PLAN["list"]["key"]
    found = gql("query($ns:String!,$k:String!){ shop{ metafield(namespace:$ns, key:$k){ value } } }", {"ns": ns, "k": key})
    ids = json.loads(((found["shop"] or {}).get("metafield") or {}).get("value") or "[]")
    if not ids:
        raise SystemExit("No free book is published yet. Publish one in Social Autopilot → Free books first.")
    print(f"Published books: {len(ids)}")


def theme():
    print("Theme")
    sec, tpl = PLAN["section"], PLAN["template"]
    theme_id = gql("{ themes(first:1, roles:[MAIN]){ nodes{ id } } }")["themes"]["nodes"][0]["id"]
    names = [tpl["base"], tpl["file"], sec["file"]]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:10){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""", {"t": theme_id, "f": names})["theme"]["files"]["nodes"]
    live = {n["filename"]: n["body"]["content"] for n in nodes}
    for name, text in live.items():
        snapshot("before", name, text)
    liquid = ((HERE / sec["liquid_file"]).read_text().replace("__NS__", PLAN["list"]["namespace"])
              .replace("__KEY__", PLAN["list"]["key"]).replace("__SIGNUP__", PLAN["signup_path"]))
    template = json.loads(re.sub(r"^\s*/\*.*?\*/\s*", "", live[tpl["base"]], flags=re.S))   # the shop's page layout
    template["sections"]["free_guides"] = {"type": sec["type"], "settings": {}}
    if "free_guides" not in template["order"]:
        template["order"].append("free_guides")
    files = [(sec["file"], liquid), (tpl["file"], json.dumps(template, indent=2, ensure_ascii=False))]
    for name, text in files:
        snapshot("after", name, text)
        print(f"  {name}: {'write' if APPLY else 'would write'}{' (new)' if name not in live else ''}")
    # The section first: the template refers to it.
    for name, text in files:
        out = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
          upsertedThemeFiles{filename} userErrors{filename code message} } }""",
                     {"t": theme_id, "f": [{"filename": name, "body": {"type": "TEXT", "value": text}}]}, "themeFilesUpsert")
        if out is not None and not out["upsertedThemeFiles"]:
            raise SystemExit(f"{name} was not written: " + json.dumps(out)[:600])


def page():
    p, suffix = PLAN["page"], PLAN["template"]["suffix"]
    found = gql("query($q:String!){ pages(first:1, query:$q){ nodes{ id } } }", {"q": "handle:" + p["handle"]})["pages"]["nodes"]
    fields = {"title": p["title"], "handle": p["handle"], "body": p["body"], "templateSuffix": suffix, "isPublished": True}
    if found:
        print(f"Page {p['handle']}: update")
        mutate("mutation($id:ID!,$p:PageUpdateInput!){ pageUpdate(id:$id,page:$p){ userErrors{field message} } }",
               {"id": found[0]["id"], "p": fields}, "pageUpdate")
        return found[0]["id"]
    print(f"Page {p['handle']}: create")
    made = mutate("mutation($p:PageCreateInput!){ pageCreate(page:$p){ page{id} userErrors{field message} } }", {"p": fields}, "pageCreate")
    return made["page"]["id"] if made else None


def menu(page_id):
    m = PLAN["menu"]
    item = "id title type url resourceId"
    current = next(x for x in gql("{ menus(first:30){ nodes{ id handle title items{ %s items{ %s items{ %s } } } } } }"
                                  % (item, item, item))["menus"]["nodes"] if x["handle"] == m["handle"])
    snapshot("before", f"menu-{m['handle']}.json", json.dumps(current, indent=1))

    def keep(i):
        out = {"id": i["id"], "title": i["title"], "type": i["type"], "items": [keep(c) for c in i.get("items", [])]}
        out.update({"resourceId": i["resourceId"]} if i["resourceId"] else {"url": i["url"]})
        return out

    items = [keep(i) for i in current["items"]]
    titles = [i["title"] for i in items]
    if m["title"] in titles:
        print(f"Menu {m['handle']}: '{m['title']}' already there")
        return
    at = titles.index(m["after"]) + 1 if m["after"] in titles else len(items)
    new = {"title": m["title"], "type": "PAGE", "resourceId": page_id, "items": []} if page_id else \
          {"title": m["title"], "type": "HTTP", "url": f"/pages/{PLAN['page']['handle']}", "items": []}
    items.insert(at, new)
    snapshot("after", f"menu-{m['handle']}.json", json.dumps(items, indent=1))
    print(f"Menu {m['handle']}:", " | ".join(i["title"] for i in items))
    mutate("mutation($id:ID!,$t:String!,$h:String!,$i:[MenuItemUpdateInput!]!){ menuUpdate(id:$id,title:$t,handle:$h,items:$i){ userErrors{field message} } }",
           {"id": current["id"], "t": current["title"], "h": current["handle"], "i": items}, "menuUpdate")


if __name__ == "__main__":
    print("APPLYING to the live shop" if APPLY else "DRY RUN (add --apply to change the live shop)")
    published_books()
    theme()
    menu(page())
