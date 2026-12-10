"""Founder video scripts: the owner's thoughts → video ideas → clip-shaped scripts.

One chosen model writes everything (the local model or a Models-page text model such as
Grok); nothing silently switches model. Each script has `clips_per_video` segments that
each stand alone as a short clip, because Postiz cuts the full video into clips itself.
"""
from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel, Field

from db import models as models_db
from db.social_engine import founder as videos_db
from db.social_engine import founder_scripts as scripts_db
from db.social_engine import products as product_store

from ..ai.base import LLMRequest
from ..ai.guard import claim_issues
from ..ai.llm import LLMRouter, RegistryModelProvider, primary_provider
from ..ai.prompts import compliance_rules, products_block, voice_rules
from ..context import StoreContext
from ..errors import ConfigurationError, NotFoundError
from ..markets import sold_in_market

log = logging.getLogger(__name__)

LOCAL = "local"

STYLES: dict[str, str] = {
    "mix": ("Hook and close are the exact words to say. Body is 3-5 short talking points, not full sentences, "
            "with prop or demo cues in CAPITALS (for example PICK UP the roller)."),
    "word_for_word": "Hook, body and close are all the exact words to say. Body is 4-8 full spoken sentences, one per item.",
    "bullets": "Everything is talking points: hook and close are a few words to riff on, body is 3-5 short points.",
}


class IdeaOut(BaseModel):
    title: str
    angle: str
    format: str
    product_ids: list[str] = Field(default_factory=list)


class IdeasOut(BaseModel):
    ideas: list[IdeaOut]


class SegmentOut(BaseModel):
    hook: str
    body: list[str]
    close: str


class ScriptOut(BaseModel):
    intro: str
    segments: list[SegmentOut]
    outro: str
    youtube_title: str
    youtube_description: str


# ------------------------------------------------------------------ models

async def model_choices(sctx: StoreContext) -> list[dict]:
    """The local model first, then every active text model on the Models page (e.g. Grok)."""
    local = {"id": LOCAL, "label": f"Local model ({sctx.settings.ai.model})"}
    return [local] + [{"id": m["id"], "label": m["name"]} for m in await models_db.get_active_text_models(sctx.store_id)]


def router_for(sctx: StoreContext, choice: str) -> LLMRouter:
    """A router with exactly one provider: no writer agent, no fallback."""
    ai = sctx.settings.ai
    timeout = sctx.settings.founder_videos.model_timeout_seconds    # long generations: one limit for whichever model
    provider = (primary_provider(ai.model_copy(update={"timeout_seconds": timeout})) if choice == LOCAL
                else RegistryModelProvider(sctx.store_id, choice, timeout=timeout))
    return LLMRouter(provider, None, store_id=sctx.store_id, settings=ai, writer=None, single_model=True)


async def check_choice(sctx: StoreContext, choice: str) -> None:
    if choice == LOCAL:
        return
    row = await models_db.get_model(choice)
    if not row or str(row.get("store_id") or "") != sctx.store_id or row.get("model_type") != "text" or not row.get("is_active"):
        raise ConfigurationError(f"Model '{choice}' is not an active text model on the Models page. Pick another model.")


# ----------------------------------------------------------------- prompts

def _system(sctx: StoreContext) -> str:
    settings = sctx.settings
    profile = settings.listings.profile
    founder = profile.founder_name.strip() or "the founder"
    parts = [
        f"You write scripts for short founder videos recorded seated in a podcast room by {founder}, "
        f"who speaks to camera for {profile.business_name or 'the shop'}.",
        f"About the founder: {profile.founder_bio.strip()}" if profile.founder_bio.strip() else "",
        voice_rules(settings.voice),
        compliance_rules(settings.voice),
        "The compliance rules outrank everything the founder writes. Never mention prices: they differ by country.",
        "Reply with JSON only.",
    ]
    return "\n\n".join(p for p in parts if p)


def _thoughts_block(thoughts: str) -> str:
    return f"THE FOUNDER'S OWN THOUGHTS (build on these first)\n{thoughts.strip() or '(none given)'}"


def _timing(sctx: StoreContext, minutes: int = 0) -> tuple[int, int]:
    fv = sctx.settings.founder_videos
    seconds = max(1, ((minutes or fv.script_minutes) * 60 - 2 * fv.script_intro_seconds) // fv.clips_per_video)
    return fv.clips_per_video, seconds


async def _offered_products(sctx: StoreContext, product_ids: list[str]) -> list[dict]:
    if product_ids:
        return await product_store.get_products(sctx.store_id, product_ids)
    products = await product_store.list_publishable_products(sctx.store_id)
    return [p for p in products if sold_in_market(p, sctx.settings.founder_videos.idea_market)][: sctx.settings.founder_videos.idea_products]


async def _existing_titles(store_id: str) -> list[str]:
    titles = [s["title"] for s in await scripts_db.list_scripts(store_id) if s.get("title")]
    titles += [v["title"] for v in await videos_db.list_videos(store_id) if v.get("title")]
    return titles[:80]


# ------------------------------------------------------------------- ideas

async def generate_ideas(
    sctx: StoreContext, *, thoughts: str, product_ids: list[str], count: int, model_choice: str,
) -> list[str]:
    """Ask the chosen model for video ideas; save each as an `idea` script row."""
    await check_choice(sctx, model_choice)
    fv = sctx.settings.founder_videos
    count = max(1, min(count, fv.ideas_max))
    products = await _offered_products(sctx, product_ids)
    offered = {str(p["product_id"]) for p in products}
    segments, seconds = _timing(sctx)
    product_lines = "\n".join(
        f"- {p['product_id']}: {p.get('title', '')}" + (f" ({p['product_type']})" if p.get("product_type") else "")
        for p in products
    ) or "(none: ideas about the founder, routines or the shop)"
    avoid = await _existing_titles(sctx.store_id)
    prompt = "\n\n".join([
        _thoughts_block(thoughts),
        f"PRODUCTS YOU MAY FEATURE (id: title)\n{product_lines}",
        "ALREADY MADE OR PLANNED (do not repeat)\n" + ("\n".join(f"- {t}" for t in avoid) or "(none yet)"),
        (f"TASK\nSuggest {count} varied, creative video ideas the founder could record today. Mix formats: a story, "
         "a routine or demo, common mistakes, myth vs fact, answering customer questions, a day-in-the-life, a "
         f"comparison. Each video is about {fv.script_minutes} minutes and is cut into {segments} stand-alone clips of "
         f"about {seconds} seconds, so pick ideas with {segments} clear parts."),
        ('Reply as {"ideas": [{"title": "...", "angle": "one sentence on what makes it worth watching", '
         '"format": "story | routine | mistakes | myth vs fact | questions | day in the life | comparison | other", '
         '"product_ids": ["ids from the list above, or none"]}]}'),
    ])
    request = LLMRequest(system=_system(sctx), prompt=prompt, max_tokens=fv.script_max_tokens)

    def _clean(out: IdeasOut) -> list[IdeaOut]:
        ideas = [i for i in out.ideas if i.title.strip()]
        if not ideas:
            raise ValueError("no ideas with a title")
        for idea in ideas:
            idea.product_ids = [pid for pid in idea.product_ids if str(pid) in offered]
        return ideas[:count]

    _, meta = await router_for(sctx, model_choice).structured(
        "founder.ideas", request, IdeasOut, ctx=sctx.call_context(), postprocess=_clean,
    )
    return [
        await scripts_db.create_script(sctx.store_id, {
            "status": "idea", "title": idea.title.strip(), "angle": idea.angle.strip(), "format": idea.format.strip(),
            "thoughts": thoughts.strip(), "model_choice": model_choice, "product_ids": idea.product_ids,
        })
        for idea in meta.result
    ]


# ----------------------------------------------------------------- scripts

def script_text(script: dict) -> str:
    """Every spoken line of a script, one per line."""
    lines = [script.get("intro", "")]
    for segment in script.get("segments") or []:
        lines += [segment.get("hook", ""), *(segment.get("body") or []), segment.get("close", "")]
    lines += [script.get("outro", ""), script.get("youtube_title", ""), script.get("youtube_description", "")]
    return "\n".join(str(line) for line in lines if line)


def script_summary(sctx: StoreContext, row: dict) -> str:
    """The angle plus each segment's hook: the note a linked video carries into its posts."""
    hooks = [s.get("hook", "") for s in (row.get("script") or {}).get("segments") or [] if s.get("hook")]
    text = "\n".join([row.get("angle", ""), *(f"- {h}" for h in hooks)]).strip()
    return text[: sctx.settings.founder_videos.summary_chars]


def warnings_for(sctx: StoreContext, script: dict) -> list[str]:
    health = sctx.settings.guards.health_claim_checks
    return [issue.message for issue in claim_issues(script_text(script), "", "the script", health=health)]


async def write_script(sctx: StoreContext, script_id: str) -> dict:
    """Write (or rewrite) one script with its own chosen model and style."""
    row = await scripts_db.get_script(sctx.store_id, script_id)
    if not row:
        raise NotFoundError(f"Script '{script_id}' does not exist.")
    await scripts_db.update_script(sctx.store_id, script_id, status="writing", error="")
    try:
        await check_choice(sctx, row["model_choice"])
        fv = sctx.settings.founder_videos
        minutes = row.get("minutes") or fv.script_minutes
        segments, seconds = _timing(sctx, minutes)
        products = await product_store.get_products(sctx.store_id, row["product_ids"]) if row["product_ids"] else []
        prompt = "\n\n".join([
            _thoughts_block(row["thoughts"]),
            f"THE VIDEO\nTitle: {row['title']}\nAngle: {row['angle']}\nFormat: {row['format'] or 'any'}",
            products_block(products, sctx.settings.brand, include_price=False),
            (f"TASK\nWrite the script for a {minutes}-minute video, about {fv.words_per_minute} spoken words a "
             f"minute. Intro: at most {fv.script_intro_seconds} seconds, word for word. Then exactly {segments} segments; each is "
             f"about {seconds} seconds and must stand alone as a short clip: its hook grabs a scroller who has not "
             "seen the rest, and its close lands without needing the next segment. Outro: one or two lines, word for "
             f"word. Add a YouTube title (under {fv.youtube_title_chars} characters) and a two-line YouTube description."),
            f"STYLE\n{STYLES.get(row['style'], STYLES['mix'])}",
            ('Reply as {"intro": "...", "segments": [{"hook": "...", "body": ["..."], "close": "..."}], '
             '"outro": "...", "youtube_title": "...", "youtube_description": "..."}'),
        ])

        def _check(out: ScriptOut) -> ScriptOut:
            if len(out.segments) != segments:
                raise ValueError(f"expected exactly {segments} segments, got {len(out.segments)}")
            if any(not s.hook.strip() or not s.close.strip() for s in out.segments):
                raise ValueError("every segment needs a hook and a close")
            return out

        out, _ = await router_for(sctx, row["model_choice"]).structured(
            "founder.script", LLMRequest(system=_system(sctx), prompt=prompt, max_tokens=fv.script_max_tokens),
            ScriptOut, ctx=sctx.call_context(), postprocess=_check,
        )
        script = out.model_dump()
        await scripts_db.update_script(sctx.store_id, script_id, status="scripted", script=script,
                                       warnings=warnings_for(sctx, script), error="")
    except asyncio.CancelledError:
        await scripts_db.update_script(sctx.store_id, script_id, status="failed",
                                       error="Stopped before the script was finished. Try again.")
        raise
    except Exception as exc:
        await scripts_db.update_script(sctx.store_id, script_id, status="failed", error=str(exc) or type(exc).__name__)
        raise
    return await scripts_db.get_script(sctx.store_id, script_id) or {}


async def link_script(sctx: StoreContext, video_id: str, script_id: str) -> dict:
    """Mark a video as recorded from a script: its title, products and topics carry into its posts."""
    video = await videos_db.get_video(sctx.store_id, video_id)
    if not video:
        raise NotFoundError("Founder video not found.")
    row = await scripts_db.get_script(sctx.store_id, script_id)
    if not row:
        raise NotFoundError("Script not found.")
    summary = script_summary(sctx, row)
    note = f"{video['note']}\n{summary}" if video.get("note") and summary not in video["note"] else summary
    await videos_db.update_video(
        sctx.store_id, video_id, script_id=script_id,
        title=(row.get("script") or {}).get("youtube_title") or row["title"] or video["title"],
        product_ids=row["product_ids"] or video.get("product_ids") or [], note=note,
    )
    previous = video.get("script_id") or ""
    if previous and previous != script_id:
        await scripts_db.update_script(sctx.store_id, previous, status="scripted", video_id="")
    await scripts_db.update_script(sctx.store_id, script_id, status="recorded", video_id=video_id)
    return (await videos_db.get_video(sctx.store_id, video_id)) or video


async def import_scripts(sctx: StoreContext, items: list[dict]) -> list[str]:
    """Save ready-made scripts (e.g. a hand-written batch) as `scripted` rows."""
    ids = []
    for item in items:
        script = ScriptOut.model_validate(item["script"]).model_dump()
        style = item.get("style") if item.get("style") in STYLES else "mix"
        ids.append(await scripts_db.create_script(sctx.store_id, {
            "status": "scripted", "title": str(item.get("title") or "").strip(), "angle": str(item.get("angle") or ""),
            "format": str(item.get("format") or ""), "style": style, "thoughts": str(item.get("thoughts") or ""),
            "product_ids": [str(p) for p in item.get("product_ids") or []], "script": script,
            "warnings": warnings_for(sctx, script),
        }))
    return ids


__all__ = [
    "IdeaOut", "IdeasOut", "LOCAL", "STYLES", "ScriptOut", "SegmentOut", "generate_ideas", "import_scripts",
    "check_choice", "link_script", "warnings_for",
    "model_choices", "router_for", "script_summary", "script_text", "write_script",
]
