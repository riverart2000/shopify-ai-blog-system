"""Free books: plan and write short PDF books from the founder's notes and scripts.

One chosen model writes everything (the local model or a Models-page text model such as Grok),
through the script studio's single-model router. Chapters are written one at a time and saved as
they finish, so a crash or timeout keeps the finished chapters and "Write chapters" carries on.
"""
from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel, Field

from db.social_engine import founder_books as books_db
from db.social_engine import founder_scripts as scripts_db
from db.social_engine import products as product_store

from ..ai.base import LLMRequest
from ..ai.guard import claim_issues
from ..ai.prompts import compliance_rules, products_block, voice_rules
from ..context import StoreContext
from ..errors import NotFoundError, ValidationError
from .scripts import check_choice, router_for, script_text

log = logging.getLogger(__name__)

STOPPED = "Stopped before it finished. Press the button again to carry on."


class OutlineItem(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field("", max_length=1000)


class PlanOut(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    subtitle: str = Field("", max_length=300)
    blurb: str = Field(..., min_length=1, max_length=1200)
    outline: list[OutlineItem]


class ChapterOut(BaseModel):
    body: str = Field(..., min_length=1, max_length=60000)


# ----------------------------------------------------------------- context

async def _book_or_404(sctx: StoreContext, book_id: str) -> dict:
    book = await books_db.get_book(sctx.store_id, book_id)
    if not book:
        raise NotFoundError(f"Book '{book_id}' does not exist.")
    return book


async def _scripts(sctx: StoreContext, book: dict) -> list[dict]:
    rows = [await scripts_db.get_script(sctx.store_id, sid) for sid in book["script_ids"]]
    return [r for r in rows if r]


async def source_text(sctx: StoreContext, book: dict) -> str:
    """The founder's own material for this book: chosen notes, then chosen scripts, capped in length."""
    parts: list[str] = []
    for note_id in book["note_ids"]:
        note = await scripts_db.get_note(sctx.store_id, note_id)
        if note and note["body"].strip():
            parts.append(f"NOTE\n{note['body'].strip()}")
    for script in await _scripts(sctx, book):
        parts.append(f"VIDEO SCRIPT: {script['title']}\n{script['angle']}\n{script_text(script['script'])}".strip())
    return "\n\n".join(parts)[: sctx.settings.founder_videos.note_max_chars]


async def featured_products(sctx: StoreContext, book: dict) -> list[dict]:
    ids: list[str] = []
    for script in await _scripts(sctx, book):
        ids += [pid for pid in script["product_ids"] if pid not in ids]
    return await product_store.get_products(sctx.store_id, ids) if ids else []


def _system(sctx: StoreContext) -> str:
    settings = sctx.settings
    profile = settings.listings.profile
    founder = profile.founder_name.strip() or "the founder"
    parts = [
        f"You write short, warm, practical guide books in the first person as {founder}, "
        f"founder of {profile.business_name or 'the shop'}. They are given away free on the shop's website.",
        f"About the founder: {profile.founder_bio.strip()}" if profile.founder_bio.strip() else "",
        voice_rules(settings.voice),
        compliance_rules(settings.voice),
        "The compliance rules outrank everything the founder writes. Never mention prices: they differ by country. "
        "Never invent personal stories, numbers or studies the founder did not give.",
        "Reply with JSON only.",
    ]
    return "\n\n".join(p for p in parts if p)


async def _context(sctx: StoreContext, book: dict) -> str:
    source = await source_text(sctx, book)
    products = await featured_products(sctx, book)
    return "\n\n".join(p for p in [
        f"THE FOUNDER'S OWN MATERIAL (build the book on this first)\n{source or '(none given)'}",
        f"WHAT THE BOOK SHOULD COVER\n{book['direction'].strip() or '(the founder left this open)'}",
        products_block(products, sctx.settings.brand, include_price=False) if products else "",
    ] if p)


def book_text(book: dict) -> str:
    lines = [book["title"], book["subtitle"], book["blurb"]]
    for chapter in book["chapters"]:
        lines += [chapter.get("title", ""), chapter.get("body", "")]
    return "\n".join(line for line in lines if line)


def book_warnings(sctx: StoreContext, book: dict) -> list[str]:
    health = sctx.settings.guards.health_claim_checks
    return [issue.message for issue in claim_issues(book_text(book), "", "the book", health=health)]


async def _fail(sctx: StoreContext, book_id: str, exc: BaseException) -> None:
    error = STOPPED if isinstance(exc, asyncio.CancelledError) else (str(exc) or type(exc).__name__)
    await books_db.update_book(sctx.store_id, book_id, status="failed", error=error)


# ----------------------------------------------------------------- steps

async def plan_book(sctx: StoreContext, book_id: str) -> dict:
    """Title, subtitle, blurb and an outline of exactly `chapters_count` chapters."""
    book = await _book_or_404(sctx, book_id)
    fb = sctx.settings.founder_books
    count = book["chapters_count"] or fb.chapters_default
    await books_db.update_book(sctx.store_id, book_id, status="planning", error="")
    try:
        await check_choice(sctx, book["model_choice"])
        prompt = "\n\n".join([
            await _context(sctx, book),
            f"WORKING TITLE\n{book['title'] or '(none: suggest one)'}",
            (f"TASK\nPlan a short free guide book of exactly {count} chapters. Give a title, a subtitle, a two- or "
             "three-sentence blurb that makes a visitor want it, and for each chapter a title and a one-line summary."),
            'Reply as {"title": "...", "subtitle": "...", "blurb": "...", "outline": [{"title": "...", "summary": "..."}]}',
        ])

        def _check(out: PlanOut) -> PlanOut:
            if len(out.outline) != count:
                raise ValueError(f"expected exactly {count} chapters, got {len(out.outline)}")
            return out

        out, _ = await router_for(sctx, book["model_choice"]).structured(
            "founder.book_plan", LLMRequest(system=_system(sctx), prompt=prompt, max_tokens=fb.book_max_tokens),
            PlanOut, ctx=sctx.call_context(), postprocess=_check,
        )
        await books_db.update_book(
            sctx.store_id, book_id, status="planned", title=out.title.strip(), subtitle=out.subtitle.strip(),
            blurb=out.blurb.strip(), outline=[item.model_dump() for item in out.outline], chapters=[],
            chapters_count=count, warnings=[], error="",
        )
    except BaseException as exc:
        await _fail(sctx, book_id, exc)
        raise
    return await _book_or_404(sctx, book_id)


async def _write_one(sctx: StoreContext, book: dict, index: int, notes: str = "") -> str:
    fb = sctx.settings.founder_books
    outline = book["outline"]
    item = outline[index]
    contents = "\n".join(f"{i + 1}. {c['title']}: {c.get('summary', '')}" for i, c in enumerate(outline))
    current = (book["chapters"][index].get("body", "") if index < len(book["chapters"]) else "").strip()
    prompt = "\n\n".join(p for p in [
        await _context(sctx, book),
        f"THE BOOK\n{book['title']}: {book['subtitle']}\n{book['blurb']}\n\nCONTENTS\n{contents}",
        f"THE CURRENT VERSION OF THIS CHAPTER (rewrite it)\n{current}" if notes and current else "",
        f"THE FOUNDER'S NOTES FOR THIS REWRITE\n{notes.strip()}" if notes.strip() else "",
        (f"TASK\nWrite chapter {index + 1}, \"{item['title']}\" ({item.get('summary', '')}), about {fb.chapter_words} words. "
         "Plain paragraphs separated by a blank line. You may use '## ' for a short subheading and '- ' for list items. "
         "Do not repeat the chapter title at the top."),
        'Reply as {"body": "..."}',
    ] if p)
    out, _ = await router_for(sctx, book["model_choice"]).structured(
        "founder.book_chapter", LLMRequest(system=_system(sctx), prompt=prompt, max_tokens=fb.book_max_tokens),
        ChapterOut, ctx=sctx.call_context(),
    )
    return out.body.strip()


def _padded(book: dict) -> list[dict]:
    chapters = [dict(c) for c in book["chapters"]]
    for i, item in enumerate(book["outline"]):
        if i < len(chapters):
            chapters[i]["title"] = item["title"]
        else:
            chapters.append({"title": item["title"], "body": ""})
    return chapters[: len(book["outline"])]


async def write_chapters(sctx: StoreContext, book_id: str) -> dict:
    """Write every chapter that has no text yet, saving after each one."""
    book = await _book_or_404(sctx, book_id)
    if not book["outline"]:
        raise ValidationError("Plan the book first: it has no chapters to write.")
    chapters = _padded(book)
    await books_db.update_book(sctx.store_id, book_id, status="writing", chapters=chapters, error="")
    try:
        await check_choice(sctx, book["model_choice"])
        for index, chapter in enumerate(chapters):
            if chapter["body"].strip():
                continue
            chapter["body"] = await _write_one(sctx, {**book, "chapters": chapters}, index)
            await books_db.update_book(sctx.store_id, book_id, chapters=chapters)
        done = {**book, "chapters": chapters}
        await books_db.update_book(sctx.store_id, book_id, status="written", warnings=book_warnings(sctx, done), error="")
    except BaseException as exc:
        await _fail(sctx, book_id, exc)
        raise
    return await _book_or_404(sctx, book_id)


async def rewrite_chapter(sctx: StoreContext, book_id: str, index: int, notes: str) -> dict:
    """Rewrite one chapter with the founder's notes; the others are kept as they are."""
    book = await _book_or_404(sctx, book_id)
    chapters = _padded(book)
    if not 0 <= index < len(chapters):
        raise ValidationError("That chapter does not exist.")
    await books_db.update_book(sctx.store_id, book_id, status="writing", error="")
    try:
        await check_choice(sctx, book["model_choice"])
        chapters[index]["body"] = await _write_one(sctx, {**book, "chapters": chapters}, index, notes)
        done = {**book, "chapters": chapters}
        # An unfinished book stays 'planned': Write chapters carries on from the first empty one.
        status = "written" if all(c["body"].strip() for c in chapters) else "planned"
        await books_db.update_book(sctx.store_id, book_id, status=status, chapters=chapters,
                                   warnings=book_warnings(sctx, done), error="")
    except BaseException as exc:
        await _fail(sctx, book_id, exc)
        raise
    return await _book_or_404(sctx, book_id)


__all__ = [
    "ChapterOut", "OutlineItem", "PlanOut", "STOPPED", "book_text", "book_warnings", "featured_products",
    "plan_book", "rewrite_chapter", "source_text", "write_chapters",
]
