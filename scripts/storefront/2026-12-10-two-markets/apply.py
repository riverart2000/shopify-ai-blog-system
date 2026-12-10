#!/usr/bin/env python3
"""UK and US markets: turn on the "ships from" line in Social Autopilot captions, and make the
"page not found" page useful for a shopper who opened a product sold only in another country.
Settings are in plan.json.

Dry run (default) prints what would change. The live theme file is saved to
themes/live-snapshots/<date>-before/ before anything is written, and to <date>-after/ after.

Usage (from the repo root, production database; the server must already run the two-markets code):
  set -a; . .runtime/m5/release/ai-blog-generator-python-server/.env; set +a
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-10-two-markets/apply.py [--apply]
"""
import json, os, pathlib, sys, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PLAN = json.loads((HERE / "plan.json").read_text())
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import APPLY, gql, mutate  # noqa: E402


def snapshot(kind, name, text):
    path = ROOT / f"{PLAN['snapshot_dir']}-{kind}" / name
    if kind == "before" and path.exists():
        return  # keep the first, true original when the script is run again
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def social(path, body=None):
    key = os.environ.get("AI_BLOG_BACKEND_API_KEY", "")
    if not key:
        raise SystemExit("Load the server's .env first (AI_BLOG_BACKEND_API_KEY is not set).")
    request = urllib.request.Request(PLAN["social_api_url"] + path, method="POST" if body else "GET",
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"x-api-key": key, "content-type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def ship_lines():
    wanted = PLAN["ship_lines"]
    current = social("/settings")["settings"]["captions"]
    if "ship_lines" not in current and not APPLY:
        print("Ship lines: the live server runs older code; would set", json.dumps(wanted, ensure_ascii=False))
        return
    if "ship_lines" not in current:
        raise SystemExit("The live server doesn't know ship lines yet: deploy the two-markets code first.")
    if current["ship_lines"] == wanted:
        print("Ship lines: already set")
        return
    print("Ship lines:", json.dumps(wanted, ensure_ascii=False))
    if APPLY:
        saved = social("/settings", {"patch": {"captions": {"ship_lines": wanted}}})["settings"]["captions"]["ship_lines"]
        assert saved == wanted, saved


def not_found_page():
    nf = PLAN["not_found"]
    theme_id = gql("{ themes(first:1, roles:[MAIN]){ nodes{ id } } }")["themes"]["nodes"][0]["id"]
    nodes = gql("""query($t:ID!,$f:[String!]){ theme(id:$t){ files(filenames:$f, first:1){
      nodes{ filename body{ ... on OnlineStoreThemeFileBodyText{content} } } } } }""", {"t": theme_id, "f": [nf["file"]]})["theme"]["files"]["nodes"]
    live = nodes[0]["body"]["content"]
    snapshot("before", nf["file"], live)
    if "data-wrong-country" in live:
        print(f"{nf['file']}: already changed")
        return
    live = (ROOT / f"{PLAN['snapshot_dir']}-before" / nf["file"]).read_text()   # build on the true original
    if live.count(nf["replaces"]) != 1:
        raise SystemExit(f"{nf['file']} no longer has exactly one {nf['replaces']}: check the live theme by hand.")
    liquid = ((HERE / nf["liquid_file"]).read_text().replace("__HEADING__", nf["heading"])
              .replace("__TEXT__", nf["text"]).replace("__BLOCKS__", nf["replaces"]))
    text = live.replace(nf["replaces"], liquid.strip())
    snapshot("after", nf["file"], text)
    print(f"  {nf['file']}: {'write' if APPLY else 'would write'}\n" + "\n".join("    " + line for line in liquid.strip().splitlines()))
    out = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
      upsertedThemeFiles{filename} userErrors{filename code message} } }""",
                 {"t": theme_id, "f": [{"filename": nf["file"], "body": {"type": "TEXT", "value": text}}]}, "themeFilesUpsert")
    if out is not None and not out["upsertedThemeFiles"]:
        raise SystemExit(f"{nf['file']} was not written: " + json.dumps(out)[:600])


if __name__ == "__main__":
    print("APPLYING to the live shop" if APPLY else "DRY RUN (add --apply to change the live shop)")
    ship_lines()
    not_found_page()
