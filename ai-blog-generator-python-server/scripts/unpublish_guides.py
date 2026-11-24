"""Hide guide articles for products that are no longer sold, and redirect their addresses.

    cd ai-blog-generator-python-server
    DB_PATH=<live database> python scripts/unpublish_guides.py ../docs/store/guide-repoints-2026-11-20.json           # show
    DB_PATH=<live database> python scripts/unpublish_guides.py ../docs/store/guide-repoints-2026-11-20.json --apply   # do
    DB_PATH=<live database> python scripts/unpublish_guides.py --restore <backup file>                                # undo

Works through the map's `unpublish` list. Each article is hidden (not deleted) and its address is redirected
to `redirect_to`, which must be a live page. A redirect that already exists for the address is re-aimed only
when it leads to another article in the same list (which would otherwise leave a chain). The app's own record of the article is marked `unpublished`, so
it is no longer offered as an internal link or counted as a product guide. --restore puts all of it back.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import aiosqlite
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db  # noqa: E402
import shopify_client  # noqa: E402
from config import StoreConfig  # noqa: E402
from services import guide_repoint, product_blog_sync as pbs  # noqa: E402


async def _status(client: httpx.AsyncClient, url: str) -> tuple[int, str]:
    response = await client.get(url, follow_redirects=False)
    return response.status_code, response.headers.get("location", "")


async def _mark(store_id: str, article_ids: list[int], status: str, was: str) -> int:
    """Set the app's record of these articles from `was` to `status`; returns how many records changed."""
    async with aiosqlite.connect(os.environ["DB_PATH"]) as conn:
        marks = ",".join("?" * len(article_ids))
        cursor = await conn.execute(
            f"UPDATE generations SET status=? WHERE store_id=? AND status=? AND article_id IN ({marks})",
            (status, store_id, was, *[str(i) for i in article_ids]))
        await conn.commit()
        return cursor.rowcount


async def run(args) -> None:
    plan = json.loads(Path(args.map).read_text())
    db.set_db_path(os.environ["DB_PATH"])
    store = StoreConfig.from_row(await db.get_store(args.store))
    base, blog = pbs._storefront_base(store), plan["blog"]
    by_handle = {a.handle: a for a in await shopify_client.fetch_blog_articles(store, blog, limit=250)}
    work, skipped, targets = [], [], {}
    going = {f"/blogs/{blog}/{e['article']}" for e in plan.get("unpublish") or []}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "guide-check"}) as client:
        for entry in plan.get("unpublish") or []:
            article, target = by_handle.get(entry["article"]), entry["redirect_to"]
            if not article:
                skipped.append(f"{entry['article']}: article not found")
                continue
            if target not in targets:
                targets[target] = (await _status(client, base + target))[0]
            if targets[target] != 200:
                skipped.append(f"{entry['article']}: {target} is not a live page ({targets[target]})")
                continue
            path = f"/blogs/{blog}/{article.handle}"
            existing = await shopify_client.find_url_redirect(store, path)
            if existing and existing["target"] != target and existing["target"].rstrip("/") not in going:
                skipped.append(f"{entry['article']}: already redirects to {existing['target']}")
                continue
            if not article.published_at and existing and existing["target"] == target:
                skipped.append(f"{entry['article']}: already done")
                continue
            work.append((article, path, target, existing))
        for article, path, target, _ in work:
            print(f"{'HIDE ' if args.apply else 'WOULD hide'}: {article.title[:62]}  ->  {target}")
        for line in skipped:
            print("SKIP", line)
        if not args.apply or not work:
            print(f"{len(work)} to hide, {len(skipped)} skipped. Nothing changed." if not args.apply else "Nothing to do.")
            return

        saved = {"saved_at": int(time.time()), "store": args.store, "blog": blog, "articles": [],
                 "repoints": {p: h for p, h in (await guide_repoint.repoints(args.store)).items()
                              if p in {w[1] for w in work}}}
        target_file = Path(args.backup)
        target_file.parent.mkdir(parents=True, exist_ok=True)

        def save() -> None:
            target_file.write_text(json.dumps(saved, indent=1))
            target_file.chmod(0o600)

        for article, path, target, existing in work:
            record = {"id": article.id, "blog_id": article.blog_id, "handle": article.handle, "path": path,
                      "published_at": article.published_at, "redirect_id": (existing or {}).get("id", ""),
                      "redirect_old_target": (existing or {}).get("target", "")}
            saved["articles"].append(record)
            save()                                       # written before each change, so a stop part-way can be undone
            if not existing:
                record["redirect_id"] = (await shopify_client.create_url_redirect(store, path, target))["id"]
                save()
            elif existing["target"] != target:           # it led to another article that is being hidden too
                await shopify_client.update_url_redirect(store, existing["id"], target)
            if await shopify_client.set_article_published(store, article.blog_id, article.id, False):
                raise SystemExit(f"Shopify did not hide {article.handle}: stopped. Undo with --restore {target_file}")
        ids = [a["id"] for a in saved["articles"]]
        saved["records_marked"] = await _mark(args.store, ids, "unpublished", "published")
        save()
        await guide_repoint.forget(args.store, [a["path"] for a in saved["articles"]])
        print(f"{len(ids)} article(s) hidden; {saved['records_marked']} app record(s) marked. Undo file: {target_file}")

        failed = []
        for attempt in range(6):                         # the storefront can take a little while to catch up
            failed = []
            for record, (_, path, target, _) in zip(saved["articles"], work):
                code, location = await _status(client, base + path)
                if code not in (301, 302) or not location.rstrip("/").endswith(target):
                    failed.append(f"{path}: {code} {location}")
            if not failed:
                break
            await asyncio.sleep(10)
        print("Checked on the public site: every address redirects to its page." if not failed
              else "NOT redirecting yet:\n  " + "\n  ".join(failed))


async def restore(args) -> None:
    db.set_db_path(os.environ["DB_PATH"])
    saved = json.loads(Path(args.restore).read_text())
    store = StoreConfig.from_row(await db.get_store(saved["store"]))
    for item in saved["articles"]:
        if item.get("published_at"):
            await shopify_client.set_article_published(store, item["blog_id"], item["id"], True, item["published_at"])
        if item.get("redirect_old_target"):
            await shopify_client.update_url_redirect(store, item["redirect_id"], item["redirect_old_target"])
        elif item.get("redirect_id"):
            await shopify_client.delete_url_redirect(store, item["redirect_id"])
    marked = await _mark(saved["store"], [a["id"] for a in saved["articles"]], "published", "unpublished")
    if saved.get("repoints"):
        await guide_repoint.remember(saved["store"], saved["repoints"])
    print(f"{len(saved['articles'])} article(s) shown again, redirects put back as they were; {marked} app record(s) restored.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("map", nargs="?", default="")
    parser.add_argument("--store", default="store_1")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", default=f"guide-unpublish-{time.strftime('%Y%m%d-%H%M%S')}.json")
    parser.add_argument("--restore", default="", help="show the articles again from an undo file")
    cli = parser.parse_args()
    asyncio.run(restore(cli) if cli.restore else run(cli))
