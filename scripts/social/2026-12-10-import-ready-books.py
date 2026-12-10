#!/usr/bin/env python3
"""Add the two guides made in November (7-Night Wind-Down Plan, 30-Day Routine Tracker) to Social Autopilot →
Free books as ready-made books, and ask the cover image model (Grok Image) for their covers.
Publishing stays a button press in the app (or --publish here) once the covers look right.

Dry run by default; --apply uploads. Skips a guide whose title is already a book.

Usage (from the repo root; the production server must be running):
  .runtime/m5/venv/bin/python scripts/social/2026-12-10-import-ready-books.py [--apply] [--publish]
"""
import json, os, pathlib, sys

import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parents[2]
RELEASE = ROOT / ".runtime/m5/release"
for env in (RELEASE / ".env", RELEASE / "ai-blog-generator-python-server/.env"):
    load_dotenv(env, override=True)
API = os.environ.get("SOCIAL_ENGINE_API", "http://127.0.0.1:4000/api/social-engine")
APPLY, PUBLISH = "--apply" in sys.argv, "--publish" in sys.argv
ASSETS = ROOT / "docs/store/hero-offer-assets"

GUIDES = [
    {"title": "The 7-Night Wind-Down Plan", "subtitle": "One small step each evening",
     "blurb": "Seven short evenings to help you slow down before bed: gentle stretches, easy breathing and small "
              "habits, one night at a time. Includes a tracker page and a breathing cheat sheet.",
     "pdf": ASSETS / "bio-luxe-lab-7-night-wind-down-plan.pdf",
     "cover": "a calm bedroom at dusk, linen bedding, a rolled yoga mat and a cup of herbal tea on a wooden side table"},
    {"title": "The 30-Day Routine Tracker", "subtitle": "Print it, tick it, keep going",
     "blurb": "A printable 30-day grid to keep your daily routine going, with weekly check-ins and suggested "
              "rows for each of our kits.",
     "pdf": ASSETS / "bio-luxe-lab-30-day-routine-tracker.pdf",
     "cover": "a printed planner page and a pencil on a light oak desk beside a small plant, morning sunlight"},
]


def client() -> httpx.Client:
    key = os.environ.get("AI_BLOG_BACKEND_API_KEY", "")
    if not key:
        raise SystemExit("AI_BLOG_BACKEND_API_KEY is not set in the release .env files.")
    return httpx.Client(base_url=API, headers={"x-api-key": key}, timeout=600)


def check(response: httpx.Response) -> dict:
    if response.status_code >= 400:
        raise SystemExit(f"{response.request.method} {response.request.url.path} → {response.status_code}: {response.text[:400]}")
    return response.json()


def main() -> None:
    print("APPLYING" if APPLY else "DRY RUN (add --apply to upload)")
    with client() as api:
        books = {b["title"]: b for b in check(api.get("/free-books"))["books"]}
        ids = []
        for guide in GUIDES:
            book = books.get(guide["title"])
            if book:
                print(f"{guide['title']}: already a book ({book['id']})")
            elif not APPLY:
                print(f"{guide['title']}: would upload {guide['pdf'].name} and make a cover")
                continue
            else:
                with guide["pdf"].open("rb") as pdf:
                    book = check(api.post("/free-books/ready", data={k: guide[k] for k in ("title", "subtitle", "blurb")},
                                          files={"pdf": (guide["pdf"].name, pdf, "application/pdf")}))["book"]
                print(f"{guide['title']}: uploaded ({book['id']})")
            if APPLY and not book["cover_path"]:
                book = check(api.post(f"/free-books/{book['id']}/cover", json={"prompt": guide["cover"]}))["book"]
                print(f"  cover: {book['cover_path']}")
            ids.append(book["id"])
        if APPLY and ids:
            others = [b["id"] for b in books.values() if b["id"] not in ids]
            check(api.post("/free-books/sort", json={"order": ids + others}))
        if APPLY and PUBLISH:
            for book_id in ids:
                book = check(api.post(f"/free-books/{book_id}/publish"))["book"]
                print(f"published {book['title']}: {json.dumps(book['published'])}")


if __name__ == "__main__":
    main()
