"""Free books: plan, write, cover, PDF and publish books; the storefront signup that hands them out."""
from __future__ import annotations

import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import db
from db.social_engine import founder_books as store
from db.social_engine import founder_scripts as scripts_db
from db.social_engine import jobs as jobs_db
from db.social_engine.connection import new_id
from services.social_engine.context import load_store_context
from services.social_engine.creatives.storage import write_bytes_atomic
from services.social_engine.errors import NotFoundError, RateLimited, ValidationError
from services.social_engine.founder import book_render, book_shopify
from services.social_engine.founder.books import STOPPED, ChapterOut, OutlineItem, book_warnings
from services.social_engine.founder.scripts import LOCAL, model_choices
from services.social_engine.jobs.queue import enqueue
from db import models as models_db

from .common import require_api_key, resolve_store_id

router = APIRouter(prefix="/api/social-engine", dependencies=[Depends(require_api_key)])

BOOK_JOBS = ("founder.book_plan", "founder.book_write", "founder.book_chapter")
BUSY = ("planning", "writing")
TEXT_MAX = 100_000            # request-size guard only
# shortcut: in-memory, shop-wide signup times (one key per store); resets on restart, fine for one server process.
# Shopify's proxy, Cloudflare and Caddy deliver no visitor address (checked live 10 Dec), so there is no per-visitor limit.
_SIGNUPS: dict[str, deque] = defaultdict(deque)


class CreateRequest(BaseModel):
    store_id: str = ""
    title_idea: str = Field(..., min_length=1, max_length=200)
    direction: str = Field("", max_length=TEXT_MAX)
    note_ids: list[str] = Field(default_factory=list, max_length=50)
    script_ids: list[str] = Field(default_factory=list, max_length=50)
    model: str = Field(LOCAL, min_length=1, max_length=64)
    chapters: int = Field(0, ge=0)


class StepRequest(BaseModel):
    store_id: str = ""
    model: str = Field("", max_length=64)       # "" keeps the book's model


class RewriteRequest(BaseModel):
    store_id: str = ""
    notes: str = Field("", max_length=TEXT_MAX)


class ChapterIn(ChapterOut):
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field("", max_length=60000)


class EditRequest(BaseModel):
    store_id: str = ""
    title: str = Field(..., min_length=1, max_length=200)
    subtitle: str = Field("", max_length=300)
    blurb: str = Field("", max_length=1200)
    outline: list[OutlineItem] = Field(default_factory=list, max_length=30)
    chapters: list[ChapterIn] = Field(default_factory=list, max_length=30)


class CoverRequest(BaseModel):
    store_id: str = ""
    prompt: str = Field("", max_length=1000)
    model_id: str = Field("", max_length=64)


class SortRequest(BaseModel):
    store_id: str = ""
    order: list[str] = Field(..., max_length=200)


class SignupRequest(BaseModel):
    shop: str = Field(..., min_length=1, max_length=255)
    email: str = Field(..., min_length=1, max_length=320)
    handle: str = Field(..., min_length=1, max_length=120)
    website: str = Field("", max_length=500)      # honeypot: people never see it, bots fill it


# ----------------------------------------------------------------- helpers

async def _job_active(store_id: str, book_id: str) -> bool:
    jobs = await jobs_db.list_jobs(store_id=store_id, correlation_id=book_id, limit=5)
    return any(j["type"] in BOOK_JOBS and j["status"] in jobs_db.ACTIVE_STATUSES for j in jobs)


async def _settled(store_id: str, row: dict) -> dict:
    """A book left planning/writing with no live job (the process died) is shown, and saved, as failed."""
    if row["status"] in BUSY and not await _job_active(store_id, row["id"]):
        await store.update_book(store_id, row["id"], status="failed", error=STOPPED)
        return {**row, "status": "failed", "error": STOPPED}
    return row


async def _book_or_404(store_id: str, book_id: str) -> dict:
    row = await store.get_book(store_id, book_id)
    if not row:
        raise NotFoundError("Book not found.")
    return await _settled(store_id, row)


def _refuse_while_busy(row: dict) -> None:
    if row["status"] in BUSY:
        raise ValidationError("This book is already being made. Wait for it to finish.")


def _check_chapters(sctx, count: int) -> int:
    fb = sctx.settings.founder_books
    if count and not fb.chapters_min <= count <= fb.chapters_max:
        raise ValidationError(f"Pick {fb.chapters_min} to {fb.chapters_max} chapters.")
    return count or fb.chapters_default


async def _start(sid: str, book_id: str, job_type: str, status: str, payload: dict | None = None) -> None:
    await store.update_book(sid, book_id, status=status, error="")
    _, created = await enqueue(job_type, {"book_id": book_id, **(payload or {})}, store_id=sid,
                               dedupe_key=f"founder:book:{book_id}", correlation_id=book_id)
    if not created:
        raise ValidationError("This book is already being made. Wait for it to finish.")


def _first_line(body: str) -> str:
    return (body.strip().split("\n")[0] or "(empty)")[:120]


async def _lists(sctx) -> dict[str, Any]:
    fb = sctx.settings.founder_books
    images = [r for r in await models_db.get_models(sctx.store_id) if r.get("model_type") == "image" and r.get("is_active")]
    return {
        "model_choices": await model_choices(sctx),
        "image_models": [{"id": r["id"], "label": r.get("name") or r["id"]} for r in images],
        "notes": [{"id": n["id"], "first_line": _first_line(n["body"]), "updated_at": n["updated_at"]}
                  for n in await scripts_db.list_notes(sctx.store_id)],
        "scripts": [{"id": s["id"], "title": s["title"], "status": s["status"]}
                    for s in await scripts_db.list_scripts(sctx.store_id) if s["status"] in ("scripted", "recorded")],
        "settings": {"chapters_default": fb.chapters_default, "chapters_min": fb.chapters_min,
                     "chapters_max": fb.chapters_max, "upload_max_mb": fb.upload_max_mb, "page_handle": fb.page_handle,
                     "page_url": f"{sctx.storefront_url}/pages/{fb.page_handle}"},
    }


async def _save_upload(sctx, book_id: str, upload: UploadFile, name: str, *, pdf: bool) -> str:
    limit = sctx.settings.founder_books.upload_max_mb * 1024 * 1024
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise ValidationError(f"{upload.filename or 'That file'} is over {sctx.settings.founder_books.upload_max_mb} MB.")
    if pdf and not data.startswith(b"%PDF"):
        raise ValidationError("That file isn't a PDF.")
    if not pdf:
        ext = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpg", b"RIFF": "webp"}
        found = next((e for magic, e in ext.items() if data.startswith(magic)), "")
        if not found:
            raise ValidationError("The cover must be a PNG, JPEG or WebP image.")
        name = f"{name}.{found}"
    return write_bytes_atomic(book_render.book_dir(sctx.store_id, book_id) / name, data).path


# ----------------------------------------------------------------- reading

@router.get("/free-books")
async def list_free_books(store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    sctx = await load_store_context(sid)
    books = [await _settled(sid, row) for row in await store.list_books(sid)]
    return {"books": books, **await _lists(sctx)}


@router.get("/free-books/{book_id}")
async def get_free_book(book_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    book = await _book_or_404(sid, book_id)
    return {"book": book, **await _lists(await load_store_context(sid))}


@router.get("/free-books/{book_id}/file/{kind}")
async def free_book_file(book_id: str, kind: str, store_id: str = "") -> FileResponse:
    sid = await resolve_store_id(store_id)
    book = await _book_or_404(sid, book_id)
    path = {"pdf": book["pdf_path"], "cover": book["cover_path"], "art": book["cover_art_path"]}.get(kind, "")
    if not path or not Path(path).is_file():
        raise NotFoundError("That file hasn't been made yet.")
    return FileResponse(path, filename=Path(path).name if kind == "pdf" else None)


# ----------------------------------------------------------------- making

@router.post("/free-books")
async def create_free_book(payload: CreateRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    sctx = await load_store_context(sid)
    count = _check_chapters(sctx, payload.chapters)
    book_id = await store.create_book(sid, {
        "title": payload.title_idea.strip(), "direction": payload.direction.strip(), "note_ids": payload.note_ids,
        "script_ids": payload.script_ids, "model_choice": payload.model, "chapters_count": count, "status": "draft"})
    await _start(sid, book_id, "founder.book_plan", "planning")
    return {"ok": True, "book": await store.get_book(sid, book_id)}


@router.post("/free-books/ready")
async def create_ready_book(title: str = Form(..., min_length=1, max_length=200), subtitle: str = Form("", max_length=300),
                            blurb: str = Form("", max_length=1200), pdf: UploadFile = File(...),
                            cover: UploadFile | None = File(None), store_id: str = Form("")) -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    sctx = await load_store_context(sid)
    book_id = new_id("fb")
    pdf_path = await _save_upload(sctx, book_id, pdf, f"{store.slugify(title)}.pdf", pdf=True)   # the visitor's file name
    cover_path = await _save_upload(sctx, book_id, cover, "cover", pdf=False) if cover and cover.filename else ""
    await store.create_book(sid, {"id": book_id, "kind": "ready", "status": "ready", "title": title.strip(),
                                  "subtitle": subtitle.strip(), "blurb": blurb.strip(), "pdf_path": pdf_path,
                                  "cover_path": cover_path})
    return {"ok": True, "book": await store.get_book(sid, book_id)}


@router.post("/free-books/{book_id}/plan")
async def plan_free_book(book_id: str, payload: StepRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    if payload.model:
        await store.update_book(sid, book_id, model_choice=payload.model)
    await _start(sid, book_id, "founder.book_plan", "planning")
    return {"ok": True}


@router.post("/free-books/{book_id}/write")
async def write_free_book(book_id: str, payload: StepRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    if not row["outline"]:
        raise ValidationError("Plan the book first.")
    if payload.model:
        await store.update_book(sid, book_id, model_choice=payload.model)
    await _start(sid, book_id, "founder.book_write", "writing")
    return {"ok": True}


@router.post("/free-books/{book_id}/chapters/{index}/rewrite")
async def rewrite_free_book_chapter(book_id: str, index: int, payload: RewriteRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    if not 0 <= index < len(row["outline"]):
        raise ValidationError("That chapter does not exist.")
    await _start(sid, book_id, "founder.book_chapter", "writing", {"index": index, "notes": payload.notes})
    return {"ok": True}


@router.post("/free-books/{book_id}/edit")
async def edit_free_book(book_id: str, payload: EditRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    sctx = await load_store_context(sid)
    fields = {"title": payload.title.strip(), "subtitle": payload.subtitle.strip(), "blurb": payload.blurb.strip()}
    if row["kind"] == "written":
        outline = [o.model_dump() for o in payload.outline]
        chapters = [c.model_dump(include={"title", "body"}) for c in payload.chapters]
        done = {**row, **fields, "outline": outline, "chapters": chapters}
        written = bool(chapters) and len(chapters) == len(outline) and all(c["body"].strip() for c in chapters)
        status = "written" if written else ("planned" if outline else row["status"])
        fields.update(outline=outline, chapters=chapters, warnings=book_warnings(sctx, done), status=status, error="")
    await store.update_book(sid, book_id, **fields)
    return {"ok": True, "book": await store.get_book(sid, book_id)}


@router.post("/free-books/{book_id}/cover")
async def cover_free_book(book_id: str, payload: CoverRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    await _book_or_404(sid, book_id)
    sctx = await load_store_context(sid)
    book = await book_render.make_cover_art(sctx, book_id, payload.prompt, model_id=payload.model_id)
    return {"ok": True, "book": book}


@router.post("/free-books/{book_id}/pdf")
async def pdf_free_book(book_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    _refuse_while_busy(await _book_or_404(sid, book_id))
    return {"ok": True, "book": await book_render.build_pdf(await load_store_context(sid), book_id)}


@router.post("/free-books/{book_id}/publish")
async def publish_free_book(book_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    sctx = await load_store_context(sid)
    if row["kind"] == "written":
        await book_render.build_pdf(sctx, book_id)     # always ship the latest edits
    return {"ok": True, "book": await book_shopify.publish_book(sctx, book_id)}


@router.post("/free-books/{book_id}/unpublish")
async def unpublish_free_book(book_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    await _book_or_404(sid, book_id)
    return {"ok": True, "book": await book_shopify.unpublish_book(await load_store_context(sid), book_id)}


@router.post("/free-books/sort")
async def sort_free_books(payload: SortRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    for position, book_id in enumerate(payload.order):
        await store.update_book(sid, book_id, sort=position)
    if any(b["published"] for b in await store.list_books(sid)):
        await book_shopify.sync_list(await load_store_context(sid))
    return {"ok": True}


@router.post("/free-books/{book_id}/delete")
async def delete_free_book(book_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    row = await _book_or_404(sid, book_id)
    _refuse_while_busy(row)
    if row["published"]:
        await book_shopify.unpublish_book(await load_store_context(sid), book_id)
    await store.delete_book(sid, book_id)
    return {"ok": True}


# ----------------------------------------------------------------- storefront signup (via the app proxy)

@router.post("/free-books/signup")
async def free_book_signup(payload: SignupRequest) -> dict[str, Any]:
    if payload.website.strip():
        return {"ok": True, "url": ""}            # a bot: look successful, do nothing
    store_row = await db.get_store_by_domain(payload.shop.strip().lower())
    if not store_row:
        raise NotFoundError("Unknown shop.")
    sctx = await load_store_context(str(store_row["id"]))
    limit = sctx.settings.founder_books.signup_per_hour
    now = time.time()
    seen = _SIGNUPS[str(store_row["id"])]
    while seen and seen[0] < now - 3600:
        seen.popleft()
    if len(seen) >= limit:
        raise RateLimited("Lots of people are signing up right now. Please try again in a little while.", retry_at=int(seen[0] + 3600))
    seen.append(now)
    url = await book_shopify.signup(sctx, email=payload.email, handle=payload.handle)
    return {"ok": True, "url": url}
