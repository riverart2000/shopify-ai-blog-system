"""UGC video ads: finished videos sent from the oMLX Video Studio on this Mac.

The studio writes `<id>.mp4` and then `<id>.json` (product link, spoken words, offer notes) into one folder.
Create a post lists them; the chosen one is copied into media storage and goes out like any premade video.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from db.social_engine import products as product_store

from ..creatives.storage import file_digest, media_path
from ..errors import NotFoundError
from .media_sources import _video_asset

logger = logging.getLogger("ai_blog_server.social_engine.pipeline")

_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,120}")


def ads_dir() -> Path:
    return Path(os.environ.get("UGC_ADS_DIR", "~/omlx-video/ads")).expanduser()


def _read(ad_id: str) -> dict[str, Any] | None:
    try:
        ad = json.loads((ads_dir() / f"{ad_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("The details file of UGC ad %s can't be read", ad_id, exc_info=True)
        return None
    return ad if isinstance(ad, dict) and (ads_dir() / f"{ad_id}.mp4").is_file() else None


def ad_video(ad_id: str) -> Path:
    path = ads_dir() / f"{ad_id}.mp4"
    if not _ID_RE.fullmatch(ad_id) or not path.is_file():
        raise NotFoundError("This UGC video ad was not found. Send it again from the Video Studio.")
    return path


async def _product_id(store_id: str, url: str) -> str:
    match = re.search(r"/products/([^/]+)", urlparse(url).path)
    if not match:
        return ""
    handle = match.group(1).lower()
    found = await product_store.list_products(store_id, search=handle, limit=50)
    return next((str(p["product_id"]) for p in found if str(p.get("handle") or "").lower() == handle), "")


async def list_ads(store_id: str) -> list[dict[str, Any]]:
    """The ads in the folder, newest first, each with this store's product when its link matches one."""
    ads = []
    for path in ads_dir().glob("*.json"):
        ad = _read(path.stem) if _ID_RE.fullmatch(path.stem) else None
        if not ad:
            continue
        text = {key: str(ad.get(key) or "") for key in
                ("title", "product_url", "spoken_text", "post_copy", "caption_style", "sent_at")}
        ads.append({"id": path.stem, **text, "product_id": await _product_id(store_id, text["product_url"])})
    return sorted(ads, key=lambda ad: ad["sent_at"], reverse=True)


async def attach(store_id: str, post_id: str, ad_id: str) -> dict[str, Any]:
    """Copy the ad's video for this post, so later edits or resends never change it."""
    src = ad_video(ad_id)
    dest = media_path(store_id, post_id, "story", 0, "mp4")
    await asyncio.to_thread(shutil.copyfile, src, dest)
    sha256, size = await asyncio.to_thread(file_digest, dest)
    return await _video_asset(str(dest), size, sha256, "video/mp4", source="ugc_ad")
