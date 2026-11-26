"""Point a guide article at a different product when the one it was written about is no longer sold.

A guide keeps bringing visitors after its product is removed, but its "Shop …" link then leads nowhere
useful. `repoint_html` rewrites every link to the old product (on any of the store's domains) to the
replacement, relabels it, and adds one plain sentence saying the original is no longer listed. Nothing
else in the article changes, and running it twice gives the same result. When no product is close enough,
the replacement can be a collection page (`collection=True`); the sentence then makes no claim of similarity.

The mapping (article path → product handle) is kept in engine state so store results credit the visits
to the replacement product.
"""
from __future__ import annotations

import html
import re
from urllib.parse import unquote, urlsplit

from db.social_engine import observability

_ANCHOR = re.compile(r"<a\b(?P<attrs>[^>]*)>(?P<label>.*?)</a>", re.IGNORECASE | re.DOTALL)
_HREF = re.compile(r"""(href\s*=\s*)(['"])(.*?)\2""", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<[^>]+>")
_NOTE_ATTR = 'data-guide-repoint="true"'
_NOTE = re.compile(r"<p " + re.escape(_NOTE_ATTR) + r">.*?</p>\n?", re.DOTALL)
_STATE_KEY = "guide_repoints:{}"


def _path(href: str) -> str:
    return unquote(urlsplit(html.unescape(href).strip()).path).rstrip("/").lower()


def _handle(href: str) -> str:
    match = re.search(r"/products/([^/]+)$", _path(href))
    return match.group(1) if match else ""


def _is_cta(label_html: str) -> bool:
    label = re.sub(r"\s+", " ", html.unescape(_TAGS.sub(" ", label_html))).strip().lower()
    return label == "shop this product" or label.startswith("shop ")


def repoint_html(body: str, *, old_handles: set[str], new_url: str, new_title: str,
                 collection: bool = False) -> tuple[str, int]:
    """Return (new body, links changed). Links to `old_handles` go to `new_url` and take the new title.

    `new_url` is a product page, or a collection page when `collection` is true.
    """
    old = {h.lower() for h in old_handles}
    title = html.escape(html.unescape(new_title).strip())
    if collection:
        title = f"{title} collection"
    shop = f"Shop the {title}" if collection else f"Shop {title}"
    url = html.escape(new_url.strip(), quote=True)
    changed = 0

    def swap(match: re.Match) -> str:
        nonlocal changed
        attrs = match.group("attrs")
        href = _HREF.search(attrs)
        if not href or _handle(href.group(3)) not in old:
            return match.group(0)
        changed += 1
        label = shop if _is_cta(match.group("label")) else title
        return f"<a{attrs[:href.start(3)]}{url}{attrs[href.end(3):]}>{label}</a>"

    body = _ANCHOR.sub(swap, _NOTE.sub("", body or ""))
    if collection:  # the related list labels each product link "(product)", which a collection is not
        body = re.sub(re.escape(f">{title}</a>") + r"\s*\(product\)", f">{title}</a>", body)
    if collection:
        note = (f'<p {_NOTE_ATTR}><em>The product this article describes is no longer listed. '
                f'You can browse our {title} instead.</em></p>\n')
    else:
        note = (f'<p {_NOTE_ATTR}><em>The exact product this article describes is no longer listed. '
                f'The closest one we stock now is the {title}.</em></p>\n')
    new_path = _path(new_url)
    for match in _ANCHOR.finditer(body):
        href = _HREF.search(match.group("attrs"))
        if href and _path(href.group(3)) == new_path and _is_cta(match.group("label")):
            start = body.rfind("<p", 0, match.start())   # put the note before the paragraph holding the link
            at = start if start >= 0 and "</p>" not in body[start:match.start()] else match.start()
            return body[:at] + note + body[at:], changed
    cta = f'<p><a href="{url}" target="_blank" rel="noopener">{shop}</a></p>'
    return f"{body.rstrip()}\n{note}{cta}", changed


def is_repointed(body: str) -> bool:
    """True when `repoint_html` has already pointed this article at a replacement."""
    return _NOTE_ATTR in (body or "")


async def remember(store_id: str, mapping: dict[str, str]) -> dict[str, str]:
    """Add article path → replacement product handle to the stored mapping and return all of it."""
    current = await repoints(store_id)
    current.update({path.lower(): handle.lower() for path, handle in mapping.items()})
    await observability.set_state(_STATE_KEY.format(store_id), current)
    return current


async def forget(store_id: str, paths: list[str]) -> None:
    """Drop articles from the stored mapping (they were unpublished)."""
    current = await repoints(store_id)
    for path in paths:
        current.pop(path.lower(), None)
    await observability.set_state(_STATE_KEY.format(store_id), current)


async def repoints(store_id: str) -> dict[str, str]:
    value = await observability.get_state(_STATE_KEY.format(store_id))
    return dict(value) if isinstance(value, dict) else {}
