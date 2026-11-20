"""Point guide articles whose product was removed at a replacement product still on sale, or, where the map
lists them under `repoint_to_collection`, at a collection page.

    cd ai-blog-generator-python-server
    DB_PATH=<live database> python scripts/repoint_guides.py ../docs/store/guide-repoints-2026-11-20.json           # show
    DB_PATH=<live database> python scripts/repoint_guides.py ../docs/store/guide-repoints-2026-11-20.json --apply   # do

Before anything is changed the original article bodies are saved to --backup. An entry is skipped when the
replacement is not on sale (or the collection has nothing on sale), or when the article's own product is back
on sale.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db  # noqa: E402
import shopify_client  # noqa: E402
from config import StoreConfig  # noqa: E402
from services import guide_repoint, product_blog_sync as pbs  # noqa: E402


async def _collections(store) -> dict[str, str]:
    """Handle → title of every collection with at least one product on sale."""
    data = await shopify_client.graphql_request(store, """{ collections(first: 250) { nodes {
        handle title products(first: 50) { nodes { status } } } } }""")
    return {c["handle"]: c["title"] for c in data["collections"]["nodes"]
            if any(p["status"] == "ACTIVE" for p in c["products"]["nodes"])}


async def run(args) -> None:
    plan = json.loads(Path(args.map).read_text())
    db.set_db_path(os.environ["DB_PATH"])
    row = await db.get_store(args.store)
    store = StoreConfig.from_row(row)
    base = pbs._storefront_base(store)
    products, articles, _ = await pbs._load_sources(store, plan["blog"])
    on_sale = {str(p["handle"]).lower(): p for p in products if str(p.get("status")).upper() == "ACTIVE"}
    by_handle = {a.handle: a for a in articles}
    work, backup, skipped = [], [], []
    to_collection = plan.get("repoint_to_collection") or []
    collections = await _collections(store) if to_collection else {}
    for entry in [*plan["repoint"], *to_collection]:
        article = by_handle.get(entry["article"])
        if not article:
            skipped.append(f"{entry['article']}: article not found")
            continue
        if entry["was"].lower() in on_sale:
            skipped.append(f"{entry['article']}: its own product is on sale again")
            continue
        if "collection" in entry:
            title = collections.get(entry["collection"])
            if not title:
                skipped.append(f"{entry['article']}: collection '{entry['collection']}' has nothing on sale")
                continue
            entry = {**entry, "path": f"/collections/{entry['collection']}", "now_title": f"{title} collection"}
            body, changed = guide_repoint.repoint_html(
                article.body_html, old_handles={entry["was"]}, new_url=base + entry["path"], new_title=title, collection=True)
        else:
            new = on_sale.get(entry["now"].lower())
            if not new:
                skipped.append(f"{entry['article']}: replacement is not on sale")
                continue
            entry = {**entry, "path": f"/products/{new['handle']}"}
            body, changed = guide_repoint.repoint_html(
                article.body_html, old_handles={entry["was"]}, new_url=base + entry["path"], new_title=new["title"])
        if body == article.body_html:
            skipped.append(f"{entry['article']}: already done")
            continue
        work.append((article, entry, body, changed))
        backup.append({"id": article.id, "blog_id": article.blog_id, "handle": article.handle, "body_html": article.body_html})
    for article, entry, _, changed in work:
        print(f"{'APPLY' if args.apply else 'WOULD'} {changed} link(s): {article.title[:60]}  ->  {entry['now_title'][:50]}")
    for line in skipped:
        print("SKIP", line)
    if not args.apply or not work:
        print(f"{len(work)} to change, {len(skipped)} skipped. Nothing changed." if not args.apply else "Nothing to do.")
        return
    target = Path(args.backup)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"saved_at": int(time.time()), "store": args.store, "articles": backup}))
    target.chmod(0o600)
    print(f"originals saved to {target}")
    for article, entry, body, _ in work:
        stored = await shopify_client.update_article_body_html(store, article.blog_id, article.id, body)
        if entry["path"] not in stored or 'data-guide-repoint="true"' not in stored:
            raise SystemExit(f"Shopify did not store the change for {article.handle}: stopped. Originals are in {target}.")
        if "now" in entry:  # visits to the guide now count for the replacement product; a collection has none
            await guide_repoint.remember(args.store, {f"/blogs/{plan['blog']}/{article.handle}": entry["now"]})
    print(f"{len(work)} article(s) changed.")


async def restore(args) -> None:
    db.set_db_path(os.environ["DB_PATH"])
    store = StoreConfig.from_row(await db.get_store(args.store))
    saved = json.loads(Path(args.restore).read_text())
    for item in saved["articles"]:
        await shopify_client.update_article_body_html(store, item["blog_id"], item["id"], item["body_html"])
    print(f"{len(saved['articles'])} article(s) put back as they were.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("map", nargs="?", default="")
    parser.add_argument("--store", default="store_1")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", default=f"guide-repoint-{time.strftime('%Y%m%d-%H%M%S')}.json")
    parser.add_argument("--restore", default="", help="put articles back from a backup file")
    cli = parser.parse_args()
    asyncio.run(restore(cli) if cli.restore else run(cli))
