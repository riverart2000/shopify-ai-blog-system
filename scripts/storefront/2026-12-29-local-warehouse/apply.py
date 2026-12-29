#!/usr/bin/env python3
"""Product pages start on the warehouse in the shopper's own country, on the live theme.

Safe to run again. To undo, upload themes/live-snapshots/2026-12-29-local-warehouse-before/ to the live theme.

Usage (from the repo root; a dry run unless --apply is given):
  DB_PATH=.runtime/m5/release/ai-blog-generator-python-server/data/ai_blog_server.db \
    .runtime/m5/venv/bin/python scripts/storefront/2026-12-29-local-warehouse/apply.py [--apply]
"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "2026-12-04-goals-delivery"))
from apply import gql, mutate  # noqa: E402

SECTION, SNIPPET = "sections/product-information.liquid", "snippets/local-warehouse.liquid"
CALL = "{% render 'local-warehouse', product: closest.product %}\n"

theme = gql("""query($f:[String!]){ themes(first:1, roles:[MAIN]){ nodes{ id name files(filenames:$f, first:1){
  nodes{ body{ ... on OnlineStoreThemeFileBodyText{content} } } } } } }""", {"f": [SECTION]})["themes"]["nodes"][0]
live = theme["files"]["nodes"][0]["body"]["content"]
new = live if CALL in live else CALL + live
for when, text in (("before", live.replace(CALL, "")), ("after", new)):
    path = HERE.parents[2] / f"themes/live-snapshots/2026-12-29-local-warehouse-{when}" / SECTION
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
files = [{"filename": SNIPPET, "body": {"type": "TEXT", "value": (HERE / "local-warehouse.liquid").read_text()}},
         {"filename": SECTION, "body": {"type": "TEXT", "value": new}}]
done = mutate("""mutation($t:ID!,$f:[OnlineStoreThemeFilesUpsertFileInput!]!){ themeFilesUpsert(themeId:$t, files:$f){
  upsertedThemeFiles{filename} userErrors{filename code message} } }""", {"t": theme["id"], "f": files}, "themeFilesUpsert")
print(theme["name"], json.dumps(done) if done else "dry run")
