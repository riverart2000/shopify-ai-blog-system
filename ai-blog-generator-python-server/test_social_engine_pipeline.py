"""Pipeline behaviour that doesn't need rendering or an LLM: approval actions,
daily slot filling, missed approvals, freshness guard, Pinterest board choice."""
from __future__ import annotations

import time

import pytest

from db.social_engine import config_store, observability
from db.social_engine import posts as post_store
from db.social_engine import products as product_store
from services.social_engine.creatives.video import ffmpeg_available
from services.social_engine.errors import ValidationError
from services.social_engine.pipeline import actions
from services.social_engine.pipeline.channels import pick_board
from services.social_engine.pipeline.freshness import check_post, compare
from services.social_engine.pipeline.generate import product_snapshot
from services.social_engine.scheduling.fill import daily_fill_status, reslot_missed_approvals


async def _channels(store_id: str) -> None:
    for cid, provider in (("ig", "instagram"), ("fb", "facebook")):
        await config_store.upsert_channel_from_publisher(store_id, {
            "channel_id": cid, "provider": provider, "name": provider.title(),
        })


async def _product(store_id: str, pid: str = "1", price: float = 20.0, available: bool = True) -> dict:
    await product_store.upsert_product(store_id, {
        "product_id": pid, "title": f"Product {pid}", "handle": f"p-{pid}", "url": f"https://x/p-{pid}",
        "price_min": price, "price_max": price, "available": available, "status": "ACTIVE",
    })
    return await product_store.get_product(store_id, pid)


async def _generated_post(store_id: str, *, status: str = "pending_approval", when: int | None = None) -> str:
    product = await _product(store_id)
    when = when or int(time.time()) + 3 * 3600
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "single_product", "product_ids": ["1"], "status": status, "scheduled_at": when,
        "options": {"channel_ids": ["ig", "fb"], "channel_times": {"ig": when, "fb": when}},
        "generation": {"product_snapshot": product_snapshot([product])},
    })
    await post_store.replace_targets(store_id, post_id, [
        {"channel_id": "ig", "provider": "instagram", "caption": "Hello", "scheduled_at": when},
        {"channel_id": "fb", "provider": "facebook", "caption": "Hello", "scheduled_at": when},
    ])
    return post_id


@pytest.mark.asyncio
async def test_approve_queues_publish_and_reject_is_guarded(se_db):
    await _channels(se_db)
    post_id = await _generated_post(se_db)
    result = await actions.approve(se_db, post_id, by="tester")
    assert result["status"] == "approved" and result["job_id"]
    post = await post_store.get_post(se_db, post_id)
    assert post["status"] == "approved" and post["approved_by"] == "tester"
    with pytest.raises(ValidationError):
        await actions.approve(se_db, post_id)  # already approved
    other = await _generated_post(se_db)
    await actions.reject(se_db, other, reason="off brand")
    assert (await post_store.get_post(se_db, other))["rejected_reason"] == "off brand"


@pytest.mark.asyncio
async def test_edit_changes_caption_and_time_but_rejects_empty_caption(se_db):
    await _channels(se_db)
    post_id = await _generated_post(se_db)
    later = int(time.time()) + 5 * 3600
    await actions.edit(se_db, post_id, target_captions={"ig": "New caption"}, scheduled_at=later)
    post = await post_store.get_post(se_db, post_id)
    ig = next(t for t in post["targets"] if t["channel_id"] == "ig")
    assert ig["caption"] == "New caption" and ig["scheduled_at"] == later and post["scheduled_at"] == later
    with pytest.raises(ValidationError):
        await actions.edit(se_db, post_id, target_captions={"ig": "   "})

    # A post whose other channels are live: only the failed version changes, then it can be retried.
    await post_store.transition_target(ig["id"], from_statuses=("pending",), to_status="published")
    fb = next(t for t in post["targets"] if t["channel_id"] == "fb")
    await post_store.transition_target(fb["id"], from_statuses=("pending",), to_status="failed", error_message="too long")
    await post_store.update_post(se_db, post_id, status="partially_published")
    await actions.edit(se_db, post_id, target_captions={"ig": "Not this one", "fb": "Shorter"})
    post = await post_store.get_post(se_db, post_id)
    by_channel = {t["channel_id"]: t for t in post["targets"]}
    assert by_channel["ig"]["caption"] == "New caption" and by_channel["fb"]["caption"] == "Shorter"
    await post_store.update_post(se_db, post_id, status="published")
    with pytest.raises(ValidationError):
        await actions.edit(se_db, post_id, target_captions={"fb": "Too late"})


@pytest.mark.asyncio
async def test_daily_fill_counts_slots_per_channel(se_db):
    await _channels(se_db)
    await _generated_post(se_db, when=int(time.time()) + 86400)
    days = await daily_fill_status(se_db, days=3)
    assert len(days) == 3
    planned = sum(c["planned"] for d in days for c in d["channels"])
    assert planned == 2  # one post → instagram + facebook
    assert all(c["target"] == 2 for d in days for c in d["channels"])


@pytest.mark.asyncio
async def test_missed_approval_moves_once_then_expires(se_db):
    await _channels(se_db)
    past = int(time.time()) - 3600
    post_id = await _generated_post(se_db, when=past)
    first = await reslot_missed_approvals(se_db)
    assert first == {"moved": 1, "expired": 0}
    post = await post_store.get_post(se_db, post_id)
    assert post["scheduled_at"] > time.time() and post["status"] == "pending_approval"
    # Simulate missing the new time too.
    await post_store.update_post(se_db, post_id, scheduled_at=past)
    second = await reslot_missed_approvals(se_db)
    assert second["expired"] == 1
    post = await post_store.get_post(se_db, post_id)
    assert post["status"] == "cancelled" and post["error_type"] == "Expired"
    assert all(t["status"] == "cancelled" for t in post["targets"])


@pytest.mark.asyncio
async def test_freshness_detects_price_change_and_sell_out(se_db):
    await _channels(se_db)
    post_id = await _generated_post(se_db)
    post = await post_store.get_post(se_db, post_id)
    assert (await check_post(se_db, post))[0] == "ok"
    await _product(se_db, price=15.0)
    verdict, reason = await check_post(se_db, post)
    assert verdict == "changed" and "price changed" in reason
    await _product(se_db, price=15.0, available=False)
    assert (await check_post(se_db, post))[0] == "sold_out"


def test_option_selling_out_makes_a_post_stale_but_a_restock_does_not():
    def snap(*in_stock):
        return product_snapshot([{"product_id": "1", "title": "Mat", "price_min": 10, "available": True, "variants": [
            {"id": v, "available": v in in_stock} for v in ("red", "blue")]}])

    assert compare(snap("red", "blue"), snap("red"))[0] == "changed"
    assert compare(snap("red"), snap("red", "blue"))[0] == "ok"
    before_this_check = {"1": {k: v for k, v in snap("red")["1"].items() if k != "variants"}}
    assert compare(before_this_check, snap("blue"))[0] == "ok"


@pytest.mark.asyncio
async def test_publish_rereads_shopify_and_skips_a_product_that_just_sold_out(se_db, monkeypatch):
    from services.social_engine.catalog import sync
    from services.social_engine.pipeline.publish import publish_post

    post_id = await _approved_facebook_post(se_db)

    async def sold_out(store_id, product_ids, **_):
        assert product_ids == ["1"]
        await _product(store_id, available=False)

    monkeypatch.setattr(sync, "refresh_products", sold_out)
    assert (await publish_post(se_db, post_id))["verdict"] == "sold_out"
    assert (await post_store.get_post(se_db, post_id))["status"] == "cancelled"


def test_compare_sale_status_change():
    before = {"1": {"price_min": 10.0, "compare_at_max": None, "on_sale": False, "available": True, "title": "A"}}
    after = {"1": {**before["1"], "on_sale": True, "compare_at_max": 12.0}}
    assert compare(before, after)[0] == "changed"
    assert compare(before, {})[0] == "sold_out"


def test_pick_board_prefers_brand_name():
    boards = [{"name": "Products", "id": "1"}, {"name": "Bioluxelab", "id": "2"}, {"name": "Other", "id": "3"}]
    assert pick_board(boards, ["BioluxeLab"])["id"] == "2"
    assert pick_board(boards, ["Unknown brand"])["id"] == "1"
    assert pick_board([], ["x"]) is None


@pytest.mark.asyncio
async def test_activity_timeline_records_actions(se_db):
    await _channels(se_db)
    post_id = await _generated_post(se_db)
    await actions.approve(se_db, post_id)
    timeline = await observability.list_activity(entity_type="post", entity_id=post_id)
    assert any("Approved" in row["message"] for row in timeline)


async def _approved_facebook_post(store_id: str) -> str:
    """A post approved for Facebook only (text needs no picture), on the dry-run publisher."""
    from services.social_engine.settings import save_settings

    await save_settings(store_id, {"enabled": True, "publisher": "dry_run"})
    await _channels(store_id)
    product = await _product(store_id)
    when = int(time.time()) + 3 * 3600
    post_id, _ = await post_store.create_post(store_id, {
        "content_type": "single_product", "product_ids": ["1"], "status": "approved", "scheduled_at": when,
        "options": {"channel_ids": ["fb"], "channel_times": {"fb": when}},
        "generation": {"product_snapshot": product_snapshot([product])},
    })
    await post_store.replace_targets(store_id, post_id, [
        {"channel_id": "fb", "provider": "facebook", "caption": "Hello there", "scheduled_at": when},
    ])
    return post_id


@pytest.mark.asyncio
async def test_publish_stopped_mid_send_is_picked_up_again_without_a_second_post(se_db, monkeypatch):
    import asyncio

    from services.social_engine.pipeline.publish import publish_post
    from services.social_engine.publishers.dry_run import DryRunPublisher

    post_id = await _approved_facebook_post(se_db)
    send = DryRunPublisher.create_posts
    sent = []

    async def stopped_after_sending(self, post):
        sent.append(await send(self, post))
        raise asyncio.CancelledError   # the worker stopped (deploy, timeout) before the answer was stored

    monkeypatch.setattr(DryRunPublisher, "create_posts", stopped_after_sending)
    with pytest.raises(asyncio.CancelledError):
        await publish_post(se_db, post_id)
    assert (await post_store.get_post(se_db, post_id))["targets"][0]["status"] == "publishing"

    result = await publish_post(se_db, post_id)   # the job runs again
    target = (await post_store.get_post(se_db, post_id))["targets"][0]
    assert result["status"] == "scheduled" and target["status"] == "scheduled"
    assert target["external_id"] == sent[0][0].external_id and len(sent) == 1   # found, not sent twice


@pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
@pytest.mark.asyncio
async def test_pinterest_video_is_sent_with_a_cover_image(se_db, monkeypatch):
    import subprocess

    from services.social_engine.creatives.storage import media_path
    from services.social_engine.creatives.video import find_binary
    from services.social_engine.pipeline.publish import publish_post
    from services.social_engine.publishers.dry_run import DryRunPublisher

    post_id = await _approved_facebook_post(se_db)
    path = media_path(se_db, post_id, "vertical", 0, "mp4")
    subprocess.run([find_binary("ffmpeg"), "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=108x192:d=2",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    video_id = await post_store.add_asset(se_db, {
        "post_id": post_id, "kind": "video", "format": "vertical", "path": str(path), "mime": "video/mp4",
        "width": 108, "height": 192, "duration_ms": 2000,
    })
    when = int(time.time()) + 3 * 3600
    await post_store.replace_targets(se_db, post_id, [
        {"channel_id": "pin", "provider": "pinterest", "caption": "Hi", "scheduled_at": when,
         "media_ids": [video_id], "settings": {"board": "b1"}},
        {"channel_id": "fb", "provider": "facebook", "caption": "Hi", "scheduled_at": when, "media_ids": [video_id]},
    ])
    send = DryRunPublisher.create_posts
    sent = {}

    async def spy(self, post):
        sent.update({t.provider: [(m.kind, m.mime) for m in t.media] for t in post.targets})
        return await send(self, post)

    monkeypatch.setattr(DryRunPublisher, "create_posts", spy)
    await publish_post(se_db, post_id)
    assert sent == {"pinterest": [("video", "video/mp4"), ("image", "image/jpeg")], "facebook": [("video", "video/mp4")]}


@pytest.mark.asyncio
async def test_reconcile_recovers_a_target_left_publishing(se_db, monkeypatch):
    import asyncio

    from services.social_engine.pipeline.publish import publish_post
    from services.social_engine.pipeline.reconcile import reconcile_store
    from services.social_engine.publishers.dry_run import DryRunPublisher

    post_id = await _approved_facebook_post(se_db)

    async def stopped_before_sending(self, post):
        raise asyncio.CancelledError

    monkeypatch.setattr(DryRunPublisher, "create_posts", stopped_before_sending)
    with pytest.raises(asyncio.CancelledError):
        await publish_post(se_db, post_id)
    await reconcile_store(se_db)
    # Not in Postiz, so it is safe to send again: back to pending instead of stuck.
    assert (await post_store.get_post(se_db, post_id))["targets"][0]["status"] == "pending"


@pytest.mark.asyncio
async def test_rejected_and_cancelled_posts_hold_no_slot(se_db):
    await _channels(se_db)
    when = int(time.time()) + 3 * 3600
    kept = await _generated_post(se_db, when=when)
    rejected = await _generated_post(se_db, when=when + 3600)
    await actions.reject(se_db, rejected, reason="off brand")
    cancelled = await _generated_post(se_db, when=when + 7200)
    await post_store.update_post(se_db, cancelled, status="cancelled")   # e.g. displaced while it was generating
    planned, _ = await post_store.create_post(se_db, {
        "content_type": "single_product", "product_ids": ["1"], "status": "planned", "scheduled_at": when + 9000,
        "options": {"channel_times": {"ig": when + 9000}},
    })
    held = await post_store.capacity_targets(se_db, when - 86400, when + 86400)
    assert {(t["post_id"], t["channel_id"]) for t in held} == {(kept, "fb"), (kept, "ig"), (planned, "ig")}
    assert len(held) == 3


@pytest.mark.asyncio
async def test_cancel_waits_while_a_channel_version_is_being_sent(se_db):
    """Cancelling mid-send would leave a post in Postiz that nothing tracks, so it is refused for the moment."""
    from routes.social_engine.promotions import PromotionAction, remove_promotion

    await _channels(se_db)
    campaign_id = await config_store.save_campaign(se_db, {
        "name": "Offer", "rule_type": "promotion", "status": "active", "config": {},
    })
    sending = await _generated_post(se_db, status="publishing")
    waiting = await _generated_post(se_db, status="pending_approval")
    for post_id in (sending, waiting):
        await post_store.update_post(se_db, post_id, campaign_id=campaign_id)
    target = (await post_store.get_post(se_db, sending))["targets"][0]
    for status in ("publishing", "uncertain"):
        await post_store.update_target(target["id"], status=status)
        with pytest.raises(ValidationError, match="being sent"):
            await actions.cancel(se_db, sending)
        assert (await post_store.get_post(se_db, sending))["status"] == "publishing"

    removed = await remove_promotion(campaign_id, PromotionAction(store_id=se_db))
    assert removed["cancelled"] == 1 and removed["still_sending"] == 1
    assert (await post_store.get_post(se_db, waiting))["status"] == "cancelled"
    assert (await post_store.get_target(target["id"]))["status"] == "uncertain"


@pytest.mark.asyncio
async def test_daily_maintenance_clears_old_media_cache_and_failed_jobs(se_db):
    import os

    from db.social_engine import jobs as job_store
    from db.social_engine.connection import connect
    from services.social_engine.creatives import storage
    from services.social_engine.jobs.queue import enqueue
    from services.social_engine.jobs.worker import Worker
    from services.social_engine.settings import save_settings

    await save_settings(se_db, {"content": {"keep_media_days": 30}})
    await _channels(se_db)
    long_ago = int(time.time()) - 40 * 86400
    files = {}
    for name, status, age in (("old", "published", long_ago), ("recent", "published", int(time.time())),
                              ("old_failed", "failed", long_ago)):   # a failed post can still be retried
        post_id = await _generated_post(se_db, status=status)
        stored = storage.save_media_bytes(se_db, post_id, "square", 0, "jpg", name.encode())
        await post_store.add_asset(se_db, {"post_id": post_id, "path": stored.path})
        os.utime(stored.path, (long_ago, long_ago))
        files[name] = stored.path
        async with connect() as conn:
            await conn.execute("UPDATE social_planned_posts SET updated_at=? WHERE id=?", (age, post_id))
            await conn.commit()
    cached = storage.write_bytes_atomic(storage.cache_dir() / "ab" / "abc", b"cache")
    os.utime(cached.path, (long_ago, long_ago))
    failed_job, _ = await job_store.enqueue("post.publish", {"post_id": "gone"})
    async with connect() as conn:
        await conn.execute("UPDATE social_jobs SET status='failed', finished_at=? WHERE id=?", (long_ago, failed_job))
        await conn.commit()

    job_id, _ = await enqueue("maintenance.prune")
    await Worker(run_periodic=False).run_once()
    result = (await job_store.get(job_id))["result"]
    assert result["media_assets"] == 1 and result["media_files"] == 1 and result["cached_images"] == 1, result
    assert not os.path.exists(files["old"]) and os.path.exists(files["recent"]) and os.path.exists(files["old_failed"])
    assert not os.path.exists(cached.path) and await job_store.get(failed_job) is None
