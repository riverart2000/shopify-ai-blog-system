"""Free books: Grok cover art, the book as HTML, and the PDF plus site cover image via headless Chrome.

Image models garble lettering, so the cover art has no text: the title is typeset over it in the
HTML. The same cover page is captured as an image for the site, so the page and the PDF match.
All model text is HTML-escaped; chapters use a tiny subset of markdown ('## ' headings, '- ' lists).
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import mimetypes
import tempfile
from pathlib import Path

from db import models as models_db
from db.social_engine import founder_books as books_db
from providers import ModelRecord, ProviderError, get_image_provider

from ..context import StoreContext
from ..creatives.brand import font_path
from ..creatives.storage import media_root, safe_segment, write_bytes_atomic
from ..errors import ConfigurationError, ExternalServiceError, NotFoundError, ValidationError
from ..http import ServiceClient
from .books import featured_products

log = logging.getLogger(__name__)


def book_dir(store_id: str, book_id: str) -> Path:
    path = media_root() / safe_segment(store_id) / "books" / safe_segment(book_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


async def _book_or_404(sctx: StoreContext, book_id: str) -> dict:
    book = await books_db.get_book(sctx.store_id, book_id)
    if not book:
        raise NotFoundError(f"Book '{book_id}' does not exist.")
    return book


# ----------------------------------------------------------------- cover art

async def _image_model(sctx: StoreContext, model_id: str) -> dict:
    if model_id:
        row = await models_db.get_model(model_id)
        if not row or str(row.get("store_id") or "") != sctx.store_id or row.get("model_type") != "image" or not row.get("is_active"):
            raise ConfigurationError(f"Image model '{model_id}' is not an active image model on the Models page.")
        return row
    rows = [r for r in await models_db.get_models(sctx.store_id) if r.get("model_type") == "image" and r.get("is_active")]
    if not rows:
        raise ConfigurationError("Add an image model (for example Grok) on the Models page to make covers.")
    return rows[0]


def cover_prompt(book: dict, extra: str) -> str:
    return (
        f"Cover artwork for a calm, premium wellness guide titled \"{book['title']}\". {extra.strip()} "
        "Portrait orientation, soft natural light, gentle botanical palette, plenty of quiet space in the upper "
        "third for a title. No text, no letters, no words, no logos, no watermarks."
    )


async def make_cover_art(sctx: StoreContext, book_id: str, extra: str = "", model_id: str = "") -> dict:
    """Ask the Models-page image model (e.g. Grok) for cover art; saves it to the book's folder."""
    book = await _book_or_404(sctx, book_id)
    row = await _image_model(sctx, model_id.strip() or sctx.settings.founder_books.cover_model_id.strip())
    record = ModelRecord.from_dict(row)
    prompt = cover_prompt(book, extra or book.get("cover_prompt") or "")
    try:
        urls = await get_image_provider(record).generate_images(prompt, count=1)
    except ProviderError as exc:
        raise ExternalServiceError("image_model", f"{record.name}: {exc}", retryable=exc.retryable) from exc
    except Exception as exc:
        raise ExternalServiceError("image_model", f"{record.name}: {type(exc).__name__}: {exc}") from exc
    if not urls:
        raise ExternalServiceError("image_model", f"{record.name} returned no image", retryable=False)
    async with ServiceClient("cdn", "", timeout=300.0) as client:
        response = await client.request("GET", urls[0], operation="books.cover_download", ctx=sctx.call_context())
    mime = response.headers.get("content-type", "").split(";")[0].strip()
    ext = {"image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
    stored = write_bytes_atomic(book_dir(sctx.store_id, book_id) / f"cover-art.{ext}", response.content)
    await books_db.update_book(sctx.store_id, book_id, cover_art_path=stored.path, cover_model_id=row["id"],
                               cover_prompt=extra or book.get("cover_prompt") or "")
    book = await _book_or_404(sctx, book_id)
    if book["kind"] == "ready":                     # no PDF build follows, so make the site cover now
        cover = await _render_cover(sctx, book)
        await books_db.update_book(sctx.store_id, book_id, cover_path=str(cover))
        book = await _book_or_404(sctx, book_id)
    return book


# ----------------------------------------------------------------- HTML

def _data_uri(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return f"data:{mime};base64,{base64.b64encode(Path(path).read_bytes()).decode()}"


def _font_face(family: str, file: str) -> str:
    return f"@font-face {{ font-family: '{family}'; src: url('{Path(file).as_uri()}'); }}"


def chapter_html(body: str) -> str:
    """Paragraphs, '## ' subheadings and '- ' lists; everything escaped."""
    out: list[str] = []
    for block in [b.strip() for b in body.replace("\r\n", "\n").split("\n\n") if b.strip()]:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        paragraph: list[str] = []
        items: list[str] = []

        def flush() -> None:
            if paragraph:
                out.append(f"<p>{' '.join(paragraph)}</p>")
                paragraph.clear()
            if items:
                out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
                items.clear()

        for line in lines:
            if line.startswith("## "):
                flush()
                out.append(f"<h3>{html.escape(line[3:].strip())}</h3>")
            elif line.startswith(("- ", "* ")):
                if paragraph:
                    flush()
                items.append(html.escape(line[2:].strip()))
            else:
                if items:
                    flush()
                paragraph.append(html.escape(line))
        flush()
    return "\n".join(out)


def _cover_html(sctx: StoreContext, book: dict, *, standalone: bool) -> str:
    art = book.get("cover_art_path") or ""
    background = f"background-image: url('{_data_uri(art)}');" if art and Path(art).is_file() else ""
    profile = sctx.settings.listings.profile
    author = profile.founder_name.strip() or profile.business_name.strip() or sctx.settings.brand.business_name
    return (
        f'<section class="cover{" standalone" if standalone else ""}" style="{background}">'
        f'<div class="cover-shade"><h1>{html.escape(book["title"])}</h1>'
        f'<p class="subtitle">{html.escape(book["subtitle"])}</p>'
        f'<p class="author">{html.escape(author)}</p></div></section>'
    )


def _styles(sctx: StoreContext, fb_width: int, fb_height: int) -> str:
    brand = sctx.settings.brand
    c = brand.colors
    heading = font_path(brand.heading_font)
    body = font_path(brand.body_font)
    return f"""
{_font_face('BookHeading', heading)}
{_font_face('BookBody', body)}
@page {{ size: A4; margin: 0; }}
* {{ box-sizing: border-box; }}
html {{ background: {c.background}; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
body {{ margin: 0; font-family: 'BookBody', sans-serif; color: {c.text}; background: {c.background}; font-size: 12.5pt; line-height: 1.6; }}
h1, h2, h3 {{ font-family: 'BookHeading', serif; color: {c.primary}; font-weight: 400; }}
.page {{ padding: 22mm 22mm 24mm; break-after: page; min-height: 297mm;
          box-decoration-break: clone; -webkit-box-decoration-break: clone; }}
.chapter p, .chapter li {{ orphans: 3; widows: 3; }}
.cover {{ width: 210mm; height: 297mm; background-color: {c.primary}; background-size: cover; background-position: center;
          position: relative; break-after: page; }}
.cover.standalone {{ width: {fb_width}px; height: {fb_height}px; }}
.cover-shade {{ position: absolute; inset: 0; padding: 14% 10% 0; text-align: center;
                background: linear-gradient(to bottom, {c.background}ee 0%, {c.background}cc 38%, {c.background}00 62%); }}
.cover h1 {{ font-size: 44pt; line-height: 1.05; margin: 0 0 6mm; }}
.cover.standalone h1 {{ font-size: {round(fb_width * 0.075)}px; }}
.cover .subtitle {{ font-size: 15pt; margin: 0 0 4mm; color: {c.secondary}; }}
.cover.standalone .subtitle {{ font-size: {round(fb_width * 0.027)}px; }}
.cover .author {{ font-size: 11pt; letter-spacing: 0.12em; text-transform: uppercase; color: {c.secondary}; }}
.cover.standalone .author {{ font-size: {round(fb_width * 0.02)}px; }}
.contents ol {{ padding-left: 1.2em; font-size: 14pt; }}
.contents li {{ margin: 3mm 0; }}
.chapter h2 {{ font-size: 28pt; margin: 0 0 2mm; }}
.chapter .number {{ color: {c.cta}; letter-spacing: 0.14em; text-transform: uppercase; font-size: 10pt; }}
.chapter h3 {{ font-size: 16pt; margin: 7mm 0 2mm; }}
.chapter ul {{ padding-left: 1.2em; }}
.products {{ list-style: none; padding: 0; }}
.products li {{ margin: 2mm 0; }}
a {{ color: {c.primary}; }}
.end {{ text-align: center; }}
"""


async def book_html(sctx: StoreContext, book: dict) -> str:
    fb = sctx.settings.founder_books
    products = await featured_products(sctx, book)
    contents = "".join(f"<li>{html.escape(ch['title'])}</li>" for ch in book["chapters"])
    chapters = "".join(
        f'<section class="page chapter"><div class="number">Chapter {i + 1}</div><h2>{html.escape(ch["title"])}</h2>'
        f"{chapter_html(ch.get('body', ''))}</section>"
        for i, ch in enumerate(book["chapters"])
    )
    product_items = "".join(
        f'<li><a href="{html.escape(sctx.product_url(p.get("handle") or ""))}">{html.escape(p.get("title") or "")}</a></li>'
        for p in products
    )
    shop = sctx.storefront_url
    end = (
        '<section class="page end">'
        + (f'<h2>What I use</h2><ul class="products">{product_items}</ul>' if product_items else "")
        + f'<p>More from {html.escape(sctx.settings.brand.business_name or shop)}: <a href="{html.escape(shop)}">{html.escape(shop)}</a></p>'
        + "</section>"
    )
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(book['title'])}</title>"
        f"<style>{_styles(sctx, fb.cover_width_px, fb.cover_height_px)}</style></head><body>"
        f"{_cover_html(sctx, book, standalone=False)}"
        f'<section class="page contents"><h2>Contents</h2><p>{html.escape(book["blurb"])}</p><ol>{contents}</ol></section>'
        f"{chapters}{end}</body></html>"
    )


def cover_only_html(sctx: StoreContext, book: dict) -> str:
    fb = sctx.settings.founder_books
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{_styles(sctx, fb.cover_width_px, fb.cover_height_px)}"
        f"body {{ width: {fb.cover_width_px}px; height: {fb.cover_height_px}px; overflow: hidden; }}</style></head>"
        f"<body>{_cover_html(sctx, book, standalone=True)}</body></html>"
    )


# ----------------------------------------------------------------- Chrome

async def _run_chrome(sctx: StoreContext, args: list[str]) -> None:
    fb = sctx.settings.founder_books
    chrome = Path(fb.chrome_path).expanduser()
    if not chrome.is_file():
        raise ConfigurationError(f"Google Chrome was not found at {chrome} (Settings → founder_books.chrome_path).")
    with tempfile.TemporaryDirectory(prefix="book-chrome-") as profile:
        process = await asyncio.create_subprocess_exec(
            str(chrome), "--headless=new", "--disable-gpu", "--no-first-run", "--allow-file-access-from-files",
            f"--user-data-dir={profile}", *args,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=fb.chrome_timeout_seconds)
        except BaseException:
            process.kill()
            await process.wait()
            raise
    if process.returncode != 0:
        raise ExternalServiceError("chrome", f"Chrome failed ({process.returncode}): {stderr.decode()[-400:]}")


async def _render_cover(sctx: StoreContext, book: dict) -> Path:
    """Screenshot the cover page (art + typeset title) to the site's cover image."""
    folder = book_dir(sctx.store_id, book["id"])
    source, tmp, cover = folder / "cover.html", folder / ".cover.tmp.png", folder / "cover.png"
    source.write_text(cover_only_html(sctx, book), encoding="utf-8")
    fb = sctx.settings.founder_books
    await _run_chrome(sctx, ["--hide-scrollbars", f"--window-size={fb.cover_width_px},{fb.cover_height_px}",
                             f"--screenshot={tmp}", source.as_uri()])
    if not tmp.is_file():
        raise ExternalServiceError("chrome", "Chrome did not write the cover image.")
    tmp.replace(cover)
    return cover


async def build_pdf(sctx: StoreContext, book_id: str) -> dict:
    """Render the written book to PDF, and its cover page to the site's cover image."""
    book = await _book_or_404(sctx, book_id)
    if book["kind"] != "written":
        raise ValidationError("A ready-made book already has its PDF.")
    if not book["chapters"] or not all(c.get("body", "").strip() for c in book["chapters"]):
        raise ValidationError("Write every chapter before making the PDF.")
    folder = book_dir(sctx.store_id, book_id)
    source = folder / "book.html"
    source.write_text(await book_html(sctx, book), encoding="utf-8")
    pdf_tmp = folder / ".book.tmp.pdf"
    await _run_chrome(sctx, ["--no-pdf-header-footer", f"--print-to-pdf={pdf_tmp}", source.as_uri()])
    if not pdf_tmp.is_file() or not pdf_tmp.read_bytes().startswith(b"%PDF"):
        raise ExternalServiceError("chrome", "Chrome did not write a PDF.")
    cover = await _render_cover(sctx, book)
    pdf = folder / f"{book['handle']}.pdf"
    pdf_tmp.replace(pdf)
    await books_db.update_book(sctx.store_id, book_id, pdf_path=str(pdf), cover_path=str(cover), error="")
    return await _book_or_404(sctx, book_id)


__all__ = ["book_dir", "book_html", "build_pdf", "chapter_html", "cover_only_html", "cover_prompt", "make_cover_art"]
