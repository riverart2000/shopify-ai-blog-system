"""Founder video scripts: ideas from Joe's thoughts, scripts, rewrites, edits."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from db.social_engine import founder as videos_store
from db.social_engine import founder_scripts as store
from db.social_engine import jobs as jobs_db
from services.social_engine.context import load_store_context
from services.social_engine.errors import NotFoundError, ValidationError
from services.social_engine.founder.scripts import LOCAL, ScriptOut, model_choices, warnings_for
from services.social_engine.jobs.queue import enqueue

from .common import require_api_key, resolve_store_id

router = APIRouter(prefix="/api/social-engine", dependencies=[Depends(require_api_key)])

STYLE_LABELS = {"mix": "Mix: hooks word for word, talking points between",
                "word_for_word": "Word for word", "bullets": "Bullet points only"}
Style = Literal["mix", "word_for_word", "bullets"]


class IdeasRequest(BaseModel):
    store_id: str = ""
    thoughts: str = Field("", max_length=4000)
    product_ids: list[str] = Field(default_factory=list, max_length=50)
    count: int = Field(1, ge=1)
    model: str = Field(LOCAL, min_length=1, max_length=64)


class WriteRequest(BaseModel):
    store_id: str = ""
    style: Style = "mix"
    model: str = Field(LOCAL, min_length=1, max_length=64)
    notes: str = Field("", max_length=4000)


class EditRequest(BaseModel):
    store_id: str = ""
    title: str = Field(..., min_length=1, max_length=200)
    script: ScriptOut


async def _ideas_state(store_id: str) -> dict:
    jobs = await jobs_db.list_jobs(store_id=store_id, job_type="founder.ideas", limit=1)
    latest = jobs[0] if jobs else None
    pending = bool(latest and latest["status"] in jobs_db.ACTIVE_STATUSES)
    error = latest.get("last_error") or "" if latest and latest["status"] == "failed" else ""
    return {"pending": pending, "error": error}


STOPPED = "Stopped before the script was finished. Press Write script to try again."


async def _job_active(store_id: str, script_id: str) -> bool:
    jobs = await jobs_db.list_jobs(store_id=store_id, job_type="founder.script", correlation_id=script_id, limit=1)
    return bool(jobs and jobs[0]["status"] in jobs_db.ACTIVE_STATUSES)


async def _settled(store_id: str, row: dict) -> dict:
    """A script left 'writing' with no live job (the process died) is shown, and saved, as failed."""
    if row["status"] == "writing" and not await _job_active(store_id, row["id"]):
        await store.update_script(store_id, row["id"], status="failed", error=STOPPED)
        return {**row, "status": "failed", "error": STOPPED}
    return row


async def _script_or_404(store_id: str, script_id: str) -> dict:
    row = await store.get_script(store_id, script_id)
    if not row:
        raise NotFoundError("Script not found.")
    return await _settled(store_id, row)


def _refuse_while_writing(row: dict) -> None:
    if row["status"] == "writing":
        raise ValidationError("This script is already being written.")


@router.get("/founder-scripts")
async def list_founder_scripts(store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    sctx = await load_store_context(sid)
    scripts = [await _settled(sid, row) for row in await store.list_scripts(sid)]
    fv = sctx.settings.founder_videos
    return {
        "scripts": scripts,
        "ideas": await _ideas_state(sid),
        "model_choices": await model_choices(sctx),
        "styles": [{"id": key, "label": label} for key, label in STYLE_LABELS.items()],
        "last_model": scripts[0]["model_choice"] if scripts else LOCAL,
        "settings": {"script_minutes": fv.script_minutes, "clips_per_video": fv.clips_per_video, "ideas_max": fv.ideas_max,
                     "ideas_default": min(fv.ideas_default, fv.ideas_max)},
    }


@router.get("/founder-scripts/{script_id}")
async def get_founder_script(script_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    return {"script": await _script_or_404(sid, script_id)}


@router.post("/founder-scripts/ideas")
async def request_ideas(payload: IdeasRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    sctx = await load_store_context(sid)
    if payload.count > sctx.settings.founder_videos.ideas_max:
        raise ValidationError(f"Ask for at most {sctx.settings.founder_videos.ideas_max} ideas at a time.")
    _, created = await enqueue("founder.ideas", {
        "thoughts": payload.thoughts, "product_ids": payload.product_ids, "count": payload.count,
        "model_choice": payload.model,
    }, store_id=sid, dedupe_key=f"founder:ideas:{sid}")
    return {"ok": True, "already_queued": not created}


@router.post("/founder-scripts/{script_id}/write")
async def write_founder_script(script_id: str, payload: WriteRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _script_or_404(sid, script_id)
    _refuse_while_writing(row)
    notes = payload.notes.strip()
    thoughts = f"{row['thoughts']}\n\n{notes}".strip() if notes else row["thoughts"]
    await store.update_script(sid, script_id, thoughts=thoughts, style=payload.style, model_choice=payload.model,
                              status="writing", error="")
    _, created = await enqueue("founder.script", {"script_id": script_id}, store_id=sid,
                               dedupe_key=f"founder:script:{script_id}", correlation_id=script_id)
    if not created:
        raise ValidationError("This script is already being written.")
    return {"ok": True}


@router.post("/founder-scripts/{script_id}/edit")
async def edit_founder_script(script_id: str, payload: EditRequest) -> dict[str, Any]:
    sid = await resolve_store_id(payload.store_id)
    row = await _script_or_404(sid, script_id)
    _refuse_while_writing(row)
    sctx = await load_store_context(sid)
    script = payload.script.model_dump()
    await store.update_script(sid, script_id, title=payload.title.strip(), script=script,
                              warnings=warnings_for(sctx, script),
                              status="recorded" if row["status"] == "recorded" else "scripted", error="")
    return {"ok": True, "script": await store.get_script(sid, script_id)}


@router.post("/founder-scripts/{script_id}/delete")
async def delete_founder_script(script_id: str, store_id: str = "") -> dict[str, Any]:
    sid = await resolve_store_id(store_id)
    row = await _script_or_404(sid, script_id)
    video = await videos_store.get_video(sid, row["video_id"]) if row.get("video_id") else None
    if video and video.get("script_id") == script_id:
        await videos_store.update_video(sid, video["id"], script_id="")
    await store.delete_script(sid, script_id)
    return {"ok": True}
