"""Ready-made posts: text written outside the engine goes out exactly as written, at a time the engine picks.

The Task Agent writes the text (an affiliate post, its link included) and hands it over here. The engine adds
what it owns: the channel's limits, a free time on the day asked for, the picture, and the Postiz call. It
writes no caption, adds no tracking to the link, shortens nothing and rewrites nothing.

`ask_model` is the other half: one question to the text model named in the brand's `ready_posts` settings.
"""
from __future__ import annotations

import asyncio
import mimetypes
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import db
from db.social_engine import config_store
from db.social_engine import posts as post_store
from db.social_engine.connection import new_id

from ..activity import record
from ..ai.base import LLMRequest
from ..ai.llm import RegistryModelProvider
from ..ai.text import measure_for
from ..context import load_store_context
from ..errors import ConfigurationError, SocialEngineError, ValidationError
from ..jobs.queue import enqueue
from ..models import READY_DAY_KEY, READY_TEXT, caption_limit, profile_for
from ..scheduling.allowance import windows_for
from ..scheduling.slots import SlotPlanner
from .generate import _platform_settings
from .media_sources import fallback_image

RULE_TYPE = "ready"
_IMAGE_SETTING = "ready_posts.image_model_id"
_ASK_SETTING = "ready_posts.ask_model_id"
_CAP_SETTING = "ready_posts.posts_per_channel_per_day"

# One at a time: the time is chosen before the picture is made, and the next request must see it taken.
_one_at_a_time = asyncio.Lock()


def _answer(post: dict) -> dict[str, Any]:
    targets = post.get("targets") or []
    return {
        "ok": True, "post_id": post["id"],
        "scheduled_at": int((targets[0] if targets else post)["scheduled_at"]),
        "picture": any(t.get("media_ids") for t in targets),
        "warnings": list((post.get("options") or {}).get("warnings") or []),
    }


async def _queue_publish(store_id: str, post_id: str) -> None:
    await enqueue("post.publish", {"post_id": post_id}, store_id=store_id,
                  dedupe_key=f"publish:{post_id}", correlation_id=post_id)


async def time_on_day(sctx, channel: dict, local_day: date, *, earliest: datetime | None = None,
                      skip_target_id: str = "") -> int | None:
    """A time on `local_day` (the brand's time zone) for a ready-made post on this channel, not before
    `earliest`; None when that day has none left. Only the network's own limits and the usual gap count.

    Also how a ready-made post that failed, or waits at a risky time, gets its new time (pipeline/problems.py):
    it is never moved to another day. `skip_target_id` is that post's own channel version."""
    schedule = sctx.settings.schedule
    start = int(datetime.combine(local_day, datetime.min.time(), tzinfo=ZoneInfo(schedule.timezone)).timestamp())
    taken = [t for t in await post_store.capacity_targets(sctx.store_id, start - 86400, start + 2 * 86400,
                                                          include_ready=True) if t.get("id") != skip_target_id]
    planner = SlotPlanner(schedule, [channel], taken, windows=await windows_for([channel]), brand_volume=False)
    slot = planner.next_slot([str(channel["channel_id"])], day=local_day, earliest=earliest)
    return int(slot.timestamp()) if slot else None


async def create_ready_post(
    store_id: str,
    *,
    channel_id: str,
    text: str,
    first_comment: str = "",
    image_prompt: str = "",
    day: str = "",
    dedupe_key: str = "",
) -> dict[str, Any]:
    """Queue `text`, unchanged, for one channel on `day` (YYYY-MM-DD in the brand's time zone; empty = today).

    Returns the post and its time, or `{"ok": False, "reason": "no_time"}` when that day has no time left.
    The same `dedupe_key` again returns the first post's answer and creates nothing."""
    key = f"{RULE_TYPE}:{dedupe_key}" if dedupe_key else ""   # its own namespace, away from the campaign rules' keys
    async with _one_at_a_time:
        earlier = await post_store.get_post_by_dedupe(store_id, key) if key else None
        if earlier:   # answered before anything is checked: a retry must learn "already sent" whatever changed since
            if earlier["status"] == "approved":   # the first call may have stopped before queueing it
                await _queue_publish(store_id, earlier["id"])
            return _answer(await post_store.get_post(store_id, earlier["id"]) or earlier)
        return await _create(store_id, key, channel_id=channel_id, text=text, first_comment=first_comment,
                             image_prompt=image_prompt, day=day)


async def _create(store_id: str, key: str, *, channel_id: str, text: str, first_comment: str, image_prompt: str,
                  day: str) -> dict[str, Any]:
    sctx = await load_store_context(store_id)
    schedule = sctx.settings.schedule
    cap = sctx.settings.ready_posts.posts_per_channel_per_day
    if cap is None:
        raise ConfigurationError(f"No daily number of ready-made posts is set: fill in {_CAP_SETTING} in the "
                                 f"brand's settings (brands/{store_id}.json).")
    channel = next((c for c in await config_store.list_channels(store_id, usable_only=True)
                    if str(c["channel_id"]) == channel_id), None)
    if channel is None:
        raise ValidationError(f"The profile '{channel_id}' is not connected and switched on for this brand.")
    name = channel.get("name") or channel_id
    profile = profile_for(channel["provider"])
    limit, measure = caption_limit(channel["provider"], channel.get("max_length")), measure_for(channel["provider"])
    if not text.strip():
        raise ValidationError("The post has no text.")
    if measure(text) > limit:
        raise ValidationError(f"The text is {measure(text)} characters long; {name} takes at most {limit}.")
    if first_comment.strip():
        if not profile.supports_comments:
            raise ValidationError(f"{profile.label} posts can't carry a first comment; leave it empty for {name}.")
        if measure(first_comment) > limit:
            raise ValidationError(
                f"The first comment is {measure(first_comment)} characters long; {name} takes at most {limit}.")
    zone = ZoneInfo(schedule.timezone)
    try:
        local_day = date.fromisoformat(day) if day else datetime.now(zone).date()
    except ValueError as exc:
        raise ValidationError(f"'{day}' is not a day. Write it like 2026-12-31.") from exc
    if profile.video_only:
        raise ValidationError(f"{profile.label} takes videos only, so a ready-made post can't go there.")
    wants_picture = bool(image_prompt.strip())
    image_model_id = sctx.settings.ready_posts.image_model_id.strip()
    if profile.media == "required" and not (wants_picture and image_model_id):
        raise ValidationError(
            f"{profile.label} posts need a picture: " + (
                f"no picture model is set ({_IMAGE_SETTING} in the brand's settings)." if wants_picture
                else "describe one for this post."))

    # The sender counts on this number per day, so it is kept here too. A failed post still counts (it may go
    # again that day); a cancelled or rejected one does not.
    day_start, day_end = (int(datetime.combine(d, datetime.min.time(), tzinfo=zone).timestamp())
                          for d in (local_day, local_day + timedelta(days=1)))
    same_day = [t for t in await post_store.list_targets(store_id, channel_id=channel_id, scheduled_from=day_start,
                                                         scheduled_to=day_end)
                if t["rule_type"] == RULE_TYPE and t["status"] != "cancelled"
                and t["post_status"] not in ("cancelled", "rejected")]
    if len(same_day) >= cap:
        return {"ok": False, "reason": "no_time",
                "message": f"{name} already has its ready-made post{'' if cap == 1 else 's'} for "
                           f"{local_day:%A %-d %B} ({cap} a day)."}

    when = await time_on_day(sctx, channel, local_day)
    if when is None:
        return {"ok": False, "reason": "no_time",
                "message": f"{name} has no time left for another post on {local_day:%A %-d %B}."}

    post_id = new_id("post")
    warnings: list[str] = []
    picture = source = ""
    if wants_picture and not image_model_id:
        warnings.append(f"No picture was made: no picture model is set ({_IMAGE_SETTING} in the brand's settings).")
    elif wants_picture:
        try:
            picture, source = await fallback_image(
                sctx, prompt=image_prompt.strip(), post_id=post_id, model_id=image_model_id,
                models_store_id=sctx.settings.ready_posts.models_store_id.strip())
        except SocialEngineError as exc:
            if profile.media == "required":
                raise ValidationError(
                    f"{profile.label} posts need a picture, and it could not be made: {exc.message}") from exc
            warnings.append(f"No picture was made: {exc.message}")

    post_id, created = await post_store.create_post(store_id, {
        "id": post_id, "rule_type": RULE_TYPE, "content_type": READY_TEXT, "status": "approved",
        "approval_mode": "auto", "publish_mode": "schedule", "scheduled_at": when, "dedupe_key": key,
        "base_caption": text,
        "options": {"raw_links": True, "warnings": warnings, READY_DAY_KEY: local_day.isoformat()},
    })
    if created:
        media_ids = []
        if picture:
            media_ids.append(await post_store.add_asset(store_id, {
                "post_id": post_id, "kind": "image", "path": picture, "source": source,
                "mime": mimetypes.guess_type(picture)[0] or "image/jpeg",
            }))
        await post_store.replace_targets(store_id, post_id, [{
            "channel_id": channel_id, "provider": channel["provider"], "caption": text,
            "first_comment": first_comment,
            "settings": {**_platform_settings(channel, READY_TEXT, {}, ""), **(channel.get("default_settings") or {})},
            "media_ids": media_ids, "scheduled_at": when,
        }])
        await record(store_id, "post", post_id, f"Ready-made post received for {name}", stage="plan")
    await _queue_publish(store_id, post_id)
    return _answer(await post_store.get_post(store_id, post_id))


async def ask_model(store_id: str, *, question: str, system: str = "") -> dict[str, str]:
    """One answer from the text model in the brand's `ready_posts.ask_model_id` (a Models-page model)."""
    sctx = await load_store_context(store_id)
    ready = sctx.settings.ready_posts
    model_id, models_store = ready.ask_model_id.strip(), ready.models_store_id.strip() or store_id
    if not model_id:
        raise ConfigurationError(f"No model is set for questions: fill in {_ASK_SETTING} in the brand's settings "
                                 f"(brands/{store_id}.json).")
    row = await db.get_model(model_id)
    if not row or str(row.get("store_id") or "") != models_store or row.get("model_type") != "text":
        raise ConfigurationError(f"{_ASK_SETTING} in the brand's settings (brands/{store_id}.json) names "
                                 f"'{model_id}', which is not a text model on the Models page of '{models_store}'.")
    reply = await RegistryModelProvider(models_store, model_id).complete(
        LLMRequest(prompt=question, system=system, json_mode=False), sctx.call_context(), operation="ready_posts.ask")
    return {"answer": reply.text, "model": reply.model}
