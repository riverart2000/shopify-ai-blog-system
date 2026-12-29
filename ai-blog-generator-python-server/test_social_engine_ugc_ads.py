"""UGC video ads: listed from the Video Studio folder and posted as a premade video."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import pytest_asyncio

from db.social_engine import posts as post_store
from db.social_engine import products as product_store
from services.social_engine.errors import NotFoundError, ValidationError
from services.social_engine.pipeline import actions, generate, publish, ugc_ads

from test_social_engine_e2e import _setup


@pytest_asyncio.fixture
async def ads(se_db, tmp_path, monkeypatch):
    monkeypatch.setenv("SOCIAL_ENGINE_MEDIA_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("UGC_ADS_DIR", str(tmp_path / "ads"))
    await _setup(se_db)
    await product_store.upsert_product(se_db, {
        "product_id": "p_comb", "title": "Scalp Comb", "handle": "scalp-comb", "status": "ACTIVE", "available": True,
        "price_min": 50.0, "price_max": 50.0, "images": [{"url": "https://cdn.test/x.jpg"}],
        "featured_image_url": "https://cdn.test/x.jpg", "url": "https://shop.test/products/scalp-comb",
    })
    folder = tmp_path / "ads"
    folder.mkdir()
    (folder / "ugc_comb_1.mp4").write_bytes(b"video")
    (folder / "ugc_comb_1.json").write_text(json.dumps({
        "title": "Scalp Comb", "product_url": "https://shop.test/products/Scalp-Comb?variant=1",
        "spoken_text": "Use code CHRISTMAS26 for 26% off.", "sent_at": "2026-12-22T15:00:00"}))
    (folder / "half_sent.json").write_text("{}")          # no video beside it
    (folder / "broken.json").write_text("{")
    (folder / "broken.mp4").write_bytes(b"x")
    return se_db


async def _channel(store_id: str) -> str:
    from db.social_engine import config_store

    await config_store.upsert_channel_from_publisher(store_id, {"channel_id": "ch_tt", "provider": "tiktok", "name": "TikTok"})
    return "ch_tt"


@pytest.mark.asyncio
async def test_lists_complete_ads_with_their_product(ads):
    listed = await ugc_ads.list_ads(ads)
    assert [(a["id"], a["product_id"]) for a in listed] == [("ugc_comb_1", "p_comb")]
    for bad in ("../secret", "missing", ""):
        with pytest.raises(NotFoundError):
            ugc_ads.ad_video(bad)


@pytest.mark.asyncio
async def test_post_carries_its_own_copy_and_keeps_it_when_regenerated(ads):
    channel = await _channel(ads)
    with pytest.raises(ValidationError):
        await actions.create_manual_post(ads, content_type="ugc_video", product_ids=[], channel_ids=[channel])
    made = await actions.create_manual_post(
        ads, content_type="ugc_video", product_ids=["p_comb"], channel_ids=[channel], ugc_ad_id="ugc_comb_1",
        caption_overrides={"source": "template"})
    post = await post_store.get_post(ads, made["post_id"])
    path = Path(post["options"]["premade_media"][0]["path"])
    (ugc_ads.ads_dir() / "ugc_comb_1.mp4").unlink()       # the post no longer needs the studio's file
    for force in (False, True):
        await generate.generate_post(ads, made["post_id"], force=force)
        assert path.read_bytes() == b"video"
    post = await post_store.get_post(ads, made["post_id"])
    assert post["status"] == "pending_approval"
    asset = await post_store.get_asset(post["targets"][0]["media_ids"][0])
    assert asset["path"] == str(path) and asset["kind"] == "video"


def test_ugc_ads_are_labelled_as_ai_content():
    assert "ugc_video" in publish.AI_CONTENT_TYPES
